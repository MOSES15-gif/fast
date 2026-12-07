from contextlib import asynccontextmanager
from datetime import datetime
import hashlib
import hmac
import secrets
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

if __package__:
    from .database import engine, get_db
else:
    from database import engine, get_db


BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
FRONTEND_DIR = PROJECT_DIR / "frontend"
UPLOAD_DIR = PROJECT_DIR / "uploads"
BACKGROUND_IMAGE = PROJECT_DIR / "agricultural-background.jpg"
MAX_IMAGE_SIZE = 5 * 1024 * 1024
bearer_scheme = HTTPBearer(auto_error=False)
CropCategory = Literal[
    "fruit",
    "vegetable",
    "grain",
    "legume",
    "root_tuber",
    "herb_spice",
    "other_crop",
]


def initialize_schema():
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                username VARCHAR(80) UNIQUE NOT NULL,
                password TEXT NOT NULL,
                role VARCHAR(20) NOT NULL,
                location TEXT NOT NULL DEFAULT '',
                contact VARCHAR(80) NOT NULL DEFAULT ''
            )
        """))
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS products (
                id SERIAL PRIMARY KEY,
                name VARCHAR(160) NOT NULL,
                price NUMERIC NOT NULL CHECK (price >= 0),
                quantity INTEGER NOT NULL CHECK (quantity >= 0),
                image_url TEXT NOT NULL,
                owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                crop_category VARCHAR(32),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """))
        connection.execute(text(
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS location TEXT NOT NULL DEFAULT ''"
        ))
        connection.execute(text(
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS contact VARCHAR(80) NOT NULL DEFAULT ''"
        ))
        connection.execute(text("""
            ALTER TABLE products
            ADD COLUMN IF NOT EXISTS owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL
        """))
        connection.execute(text(
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS crop_category VARCHAR(32)"
        ))
        connection.execute(text("""
            ALTER TABLE products
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        """))
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS auth_sessions (
                token_hash CHAR(64) PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at TIMESTAMPTZ NOT NULL
            )
        """))
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS orders (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                unit_price NUMERIC NOT NULL CHECK (unit_price >= 0),
                status VARCHAR(30) NOT NULL DEFAULT 'pending',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """))
        connection.execute(text("""
            ALTER TABLE orders
            ADD COLUMN IF NOT EXISTS seller_rating SMALLINT
            CHECK (seller_rating IS NULL OR seller_rating BETWEEN 1 AND 5)
        """))
        connection.execute(text(
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS rated_at TIMESTAMPTZ"
        ))
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    initialize_schema()
    yield


app = FastAPI(title="AgroFarm API", lifespan=lifespan)


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/style.css", include_in_schema=False)
def stylesheet():
    return FileResponse(FRONTEND_DIR / "style.css", media_type="text/css")


@app.get("/agricultural-background.jpg", include_in_schema=False)
def agricultural_background():
    return FileResponse(BACKGROUND_IMAGE, media_type="image/jpeg")


@app.get("/uploads/{filename}", include_in_schema=False)
def uploaded_image(filename: str):
    if Path(filename).name != filename:
        raise HTTPException(status_code=404, detail="Image not found")
    image_path = UPLOAD_DIR / filename
    if not image_path.is_file():
        raise HTTPException(status_code=404, detail="Image not found")
    return FileResponse(image_path)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class RegistrationInput(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    password: str = Field(min_length=8, max_length=200)
    role: Literal["farmer", "buyer"]
    location: str = Field(min_length=1, max_length=200)
    contact: str = Field(min_length=1, max_length=80)


class LoginInput(BaseModel):
    username: str
    password: str


class UserOutput(BaseModel):
    id: int
    username: str
    role: str
    location: str
    contact: str


class AuthOutput(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOutput


class ProductOutput(BaseModel):
    id: int
    name: str
    crop_category: str
    price: float
    quantity: int
    image_url: str
    seller_name: str | None = None
    seller_location: str | None = None
    seller_rating_average: float | None = None
    seller_rating_count: int = 0


class OrderInput(BaseModel):
    product_id: int = Field(gt=0)
    quantity: int = Field(gt=0, le=10000)


class OrderOutput(BaseModel):
    id: int
    product_id: int
    product_name: str
    buyer_username: str
    buyer_contact: str
    buyer_location: str
    quantity: int
    unit_price: float
    total_price: float
    status: str
    created_at: datetime
    seller_rating: int | None = None


class OrderStatusInput(BaseModel):
    status: Literal["delivered", "failed"]


class OrderStatusOutput(BaseModel):
    id: int
    status: str


class SellerRatingInput(BaseModel):
    rating: int = Field(ge=1, le=5)


class SellerRatingOutput(BaseModel):
    order_id: int
    rating: int


class PriceAverage(BaseModel):
    name: str
    category: str
    average_price: float
    listings: int


class PriceHistoryPoint(BaseModel):
    created_at: datetime
    price: float


class PriceHistory(BaseModel):
    name: str
    category: str
    average_price: float
    listings: int
    points: list[PriceHistoryPoint]


def issue_session(db: Session, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    db.execute(
        text("""
            INSERT INTO auth_sessions (token_hash, user_id, expires_at)
            VALUES (:token_hash, :user_id, NOW() + INTERVAL '12 hours')
        """),
        {"token_hash": token_hash, "user_id": user_id},
    )
    db.commit()
    return token


def hash_password(password: str) -> str:
    iterations = 600_000
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(db: Session, user_row: dict, password: str) -> bool:
    stored_password = user_row["password"]
    if stored_password.startswith("pbkdf2_sha256$"):
        try:
            algorithm, iterations_text, salt_hex, expected_hex = stored_password.split("$")
            iterations = int(iterations_text)
            if algorithm != "pbkdf2_sha256" or not 100_000 <= iterations <= 1_000_000:
                return False
            actual = hashlib.pbkdf2_hmac(
                "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), iterations
            )
            return hmac.compare_digest(actual.hex(), expected_hex)
        except ValueError:
            return False

    if not hmac.compare_digest(stored_password, password):
        return False

    db.execute(
        text("UPDATE users SET password = :password WHERE id = :user_id"),
        {"password": hash_password(password), "user_id": user_row["id"]},
    )
    db.commit()
    return True


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
):
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Sign in is required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token_hash = hashlib.sha256(credentials.credentials.encode("utf-8")).hexdigest()
    user_row = db.execute(
        text("""
            SELECT u.id, u.username, u.role, u.location, u.contact
            FROM users AS u
            JOIN auth_sessions AS s ON s.user_id = u.id
            WHERE s.token_hash = :token_hash AND s.expires_at > NOW()
        """),
        {"token_hash": token_hash},
    ).mappings().one_or_none()
    if user_row is None:
        raise HTTPException(
            status_code=401,
            detail="Your session has expired. Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return dict(user_row)


@app.post("/users/register", response_model=UserOutput, status_code=201)
def register_user(data: RegistrationInput, db: Session = Depends(get_db)):
    existing = db.execute(
        text("SELECT id FROM users WHERE username = :username"),
        {"username": data.username},
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="User already exists")

    try:
        row = db.execute(
            text("""
                INSERT INTO users (username, password, role, location, contact)
                VALUES (:username, :password, :role, :location, :contact)
                RETURNING id, username, role, location, contact
            """),
            {
                "username": data.username,
                "password": hash_password(data.password),
                "role": data.role,
                "location": data.location,
                "contact": data.contact,
            },
        ).mappings().one()
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="User already exists") from exc
    return dict(row)


@app.post("/users/login", response_model=AuthOutput)
def login_user(data: LoginInput, db: Session = Depends(get_db)):
    user_row = db.execute(
        text("""
            SELECT id, username, role, location, contact, password
            FROM users
            WHERE username = :username
        """),
        {"username": data.username},
    ).mappings().one_or_none()
    if user_row is None or not verify_password(db, user_row, data.password):
        raise HTTPException(status_code=401, detail="Invalid username or password")

    token = issue_session(db, user_row["id"])
    user_row = {key: value for key, value in user_row.items() if key != "password"}
    return {"access_token": token, "user": dict(user_row)}


@app.post("/auth/logout")
def logout_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    token_hash = hashlib.sha256(credentials.credentials.encode("utf-8")).hexdigest()
    db.execute(
        text("DELETE FROM auth_sessions WHERE token_hash = :token_hash"),
        {"token_hash": token_hash},
    )
    db.commit()
    return {"ok": True}


@app.get("/products/", response_model=list[ProductOutput])
def get_products(
    _current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = db.execute(
        text("""
            SELECT p.id, p.name, p.crop_category, p.price, p.quantity, p.image_url,
                   u.username AS seller_name, u.location AS seller_location,
                   (SELECT AVG(o.seller_rating)
                    FROM orders AS o
                    JOIN products AS rated_product ON rated_product.id = o.product_id
                    WHERE rated_product.owner_id = p.owner_id AND o.seller_rating IS NOT NULL)
                       AS seller_rating_average,
                   (SELECT COUNT(o.seller_rating)
                    FROM orders AS o
                    JOIN products AS rated_product ON rated_product.id = o.product_id
                    WHERE rated_product.owner_id = p.owner_id AND o.seller_rating IS NOT NULL)
                       AS seller_rating_count
            FROM products AS p
            LEFT JOIN users AS u ON u.id = p.owner_id
            WHERE p.crop_category IS NOT NULL
            ORDER BY p.name
        """)
    ).mappings().all()
    return [dict(row) for row in rows]


def image_extension(content_type: str, data: bytes) -> str | None:
    signatures = {
        "image/jpeg": (".jpg", lambda content: content.startswith(b"\xff\xd8\xff")),
        "image/png": (".png", lambda content: content.startswith(b"\x89PNG\r\n\x1a\n")),
        "image/webp": (
            ".webp",
            lambda content: content.startswith(b"RIFF") and content[8:12] == b"WEBP",
        ),
    }
    image_type = signatures.get(content_type)
    if image_type is None or not image_type[1](data):
        return None
    return image_type[0]


@app.post("/products/", response_model=ProductOutput, status_code=201)
def create_product(
    name: str = Form(min_length=1, max_length=160),
    crop_category: CropCategory = Form(...),
    price: float = Form(gt=0),
    quantity: int = Form(ge=0, le=1000000),
    photo: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if current_user["role"] not in {"farmer", "admin"}:
        raise HTTPException(status_code=403, detail="Only crop sellers can publish crop listings")

    image_data = photo.file.read(MAX_IMAGE_SIZE + 1)
    if len(image_data) > MAX_IMAGE_SIZE:
        raise HTTPException(status_code=413, detail="Photo must be 5 MB or smaller")
    extension = image_extension(photo.content_type or "", image_data)
    if extension is None:
        raise HTTPException(status_code=415, detail="Upload a valid JPEG, PNG, or WebP image")

    filename = f"{uuid4().hex}{extension}"
    image_path = UPLOAD_DIR / filename
    image_path.write_bytes(image_data)
    try:
        row = db.execute(
            text("""
                INSERT INTO products (
                    name, crop_category, price, quantity, image_url, owner_id
                )
                VALUES (
                    :name, :crop_category, :price, :quantity, :image_url, :owner_id
                )
                RETURNING id, name, crop_category, price, quantity, image_url
            """),
            {
                "name": name.strip(),
                "crop_category": crop_category,
                "price": price,
                "quantity": quantity,
                "image_url": f"/uploads/{filename}",
                "owner_id": current_user["id"],
            },
        ).mappings().one()
        db.commit()
    except Exception:
        db.rollback()
        image_path.unlink(missing_ok=True)
        raise
    return {
        **dict(row),
        "seller_name": current_user["username"],
        "seller_location": current_user["location"],
    }


@app.get("/prices/averages", response_model=list[PriceAverage])
def get_price_averages(
    _current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = db.execute(
        text("""
            SELECT MIN(name) AS name, crop_category AS category,
                   AVG(price) AS average_price, COUNT(*) AS listings
            FROM products
            WHERE crop_category IS NOT NULL
            GROUP BY LOWER(TRIM(name)), crop_category
            ORDER BY MIN(name)
        """)
    ).mappings().all()
    return [dict(row) for row in rows]


@app.get("/prices/history", response_model=list[PriceHistory])
def get_price_history(
    _current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = db.execute(
        text("""
            SELECT id, name, crop_category, price, created_at
            FROM products
            WHERE crop_category IS NOT NULL
            ORDER BY LOWER(TRIM(name)), crop_category, created_at, id
        """)
    ).mappings().all()

    series = {}
    for row in rows:
        key = (row["crop_category"], row["name"].strip().casefold())
        crop = series.setdefault(key, {
            "name": row["name"].strip(),
            "category": row["crop_category"],
            "prices": [],
            "points": [],
        })
        price = float(row["price"])
        crop["prices"].append(price)
        crop["points"].append({"created_at": row["created_at"], "price": price})

    return [
        {
            "name": crop["name"],
            "category": crop["category"],
            "average_price": sum(crop["prices"]) / len(crop["prices"]),
            "listings": len(crop["points"]),
            "points": crop["points"],
        }
        for crop in series.values()
    ]


@app.post("/orders/", response_model=OrderOutput, status_code=201)
def create_order(
    data: OrderInput,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    product_row = db.execute(
        text("""
            SELECT id, name, crop_category, price, quantity
            FROM products
            WHERE id = :product_id
            FOR UPDATE
        """),
        {"product_id": data.product_id},
    ).mappings().one_or_none()
    if product_row is None:
        raise HTTPException(status_code=404, detail="Crop listing not found")
    if product_row["crop_category"] is None:
        raise HTTPException(status_code=404, detail="Crop listing not found")
    if product_row["quantity"] < data.quantity:
        raise HTTPException(status_code=409, detail="Not enough crop quantity available")

    try:
        db.execute(
            text("""
                UPDATE products SET quantity = quantity - :quantity
                WHERE id = :product_id
            """),
            {"quantity": data.quantity, "product_id": data.product_id},
        )
        order_row = db.execute(
            text("""
                INSERT INTO orders (user_id, product_id, quantity, unit_price)
                VALUES (:user_id, :product_id, :quantity, :unit_price)
                RETURNING id, quantity, unit_price, status, created_at
            """),
            {
                "user_id": current_user["id"],
                "product_id": data.product_id,
                "quantity": data.quantity,
                "unit_price": product_row["price"],
            },
        ).mappings().one()
        db.commit()
    except Exception:
        db.rollback()
        raise

    return {
        "id": order_row["id"],
        "product_id": data.product_id,
        "product_name": product_row["name"],
        "buyer_username": current_user["username"],
        "buyer_contact": current_user["contact"],
        "buyer_location": current_user["location"],
        "quantity": order_row["quantity"],
        "unit_price": order_row["unit_price"],
        "total_price": order_row["unit_price"] * order_row["quantity"],
        "status": order_row["status"],
        "created_at": order_row["created_at"],
    }


@app.patch("/orders/{order_id}/status", response_model=OrderStatusOutput)
def update_order_status(
    order_id: int,
    data: OrderStatusInput,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if current_user["role"] != "buyer":
        raise HTTPException(status_code=403, detail="Only the buyer can update this order")

    order = db.execute(
        text("""
            SELECT o.user_id, o.status
            FROM orders AS o
            JOIN products AS p ON p.id = o.product_id
            WHERE o.id = :order_id AND p.crop_category IS NOT NULL
            FOR UPDATE OF o
        """),
        {"order_id": order_id},
    ).mappings().one_or_none()
    if order is None or order["user_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Crop order not found")
    if order["status"] != "pending":
        raise HTTPException(status_code=409, detail="This crop order has already been completed")

    db.execute(
        text("UPDATE orders SET status = :status WHERE id = :order_id"),
        {"status": data.status, "order_id": order_id},
    )
    db.commit()
    return {"id": order_id, "status": data.status}


@app.post("/orders/{order_id}/rating", response_model=SellerRatingOutput, status_code=201)
def rate_seller(
    order_id: int,
    data: SellerRatingInput,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if current_user["role"] != "buyer":
        raise HTTPException(status_code=403, detail="Only the buyer can rate the seller")

    order = db.execute(
        text("""
            SELECT o.user_id, o.status, o.seller_rating, p.owner_id
            FROM orders AS o
            JOIN products AS p ON p.id = o.product_id
            WHERE o.id = :order_id AND p.crop_category IS NOT NULL
            FOR UPDATE OF o
        """),
        {"order_id": order_id},
    ).mappings().one_or_none()
    if order is None or order["user_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Crop order not found")
    if order["status"] != "delivered":
        raise HTTPException(status_code=409, detail="Rate the seller after marking the crop order delivered")
    if order["seller_rating"] is not None:
        raise HTTPException(status_code=409, detail="You have already rated this seller for this order")
    if order["owner_id"] is None:
        raise HTTPException(status_code=409, detail="This crop listing has no active seller")

    db.execute(
        text("""
            UPDATE orders
            SET seller_rating = :rating, rated_at = NOW()
            WHERE id = :order_id
        """),
        {"rating": data.rating, "order_id": order_id},
    )
    db.commit()
    return {"order_id": order_id, "rating": data.rating}


@app.get("/orders/", response_model=list[OrderOutput])
def get_orders(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = db.execute(
        text("""
            SELECT o.id, o.product_id, p.name AS product_name,
                   buyer.username AS buyer_username, buyer.contact AS buyer_contact,
                   buyer.location AS buyer_location, o.quantity,
                   o.unit_price, o.quantity * o.unit_price AS total_price,
                   o.status, o.created_at, o.seller_rating
            FROM orders AS o
            JOIN products AS p ON p.id = o.product_id
            JOIN users AS buyer ON buyer.id = o.user_id
            WHERE p.crop_category IS NOT NULL
              AND (
                    (:role = 'admin')
                    OR (:role = 'farmer' AND (p.owner_id = :user_id OR o.user_id = :user_id))
                    OR (:role = 'buyer' AND o.user_id = :user_id)
              )
            ORDER BY o.created_at DESC
        """),
        {"user_id": current_user["id"], "role": current_user["role"]},
    ).mappings().all()
    return [dict(row) for row in rows]


@app.get("/products/{product_id}", response_model=ProductOutput)
def get_product(
    product_id: int,
    _current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.execute(
        text("""
            SELECT p.id, p.name, p.crop_category, p.price, p.quantity, p.image_url,
                   u.username AS seller_name, u.location AS seller_location,
                   (SELECT AVG(o.seller_rating)
                    FROM orders AS o
                    JOIN products AS rated_product ON rated_product.id = o.product_id
                    WHERE rated_product.owner_id = p.owner_id AND o.seller_rating IS NOT NULL)
                       AS seller_rating_average,
                   (SELECT COUNT(o.seller_rating)
                    FROM orders AS o
                    JOIN products AS rated_product ON rated_product.id = o.product_id
                    WHERE rated_product.owner_id = p.owner_id AND o.seller_rating IS NOT NULL)
                       AS seller_rating_count
            FROM products AS p
            LEFT JOIN users AS u ON u.id = p.owner_id
            WHERE p.id = :product_id AND p.crop_category IS NOT NULL
        """),
        {"product_id": product_id},
    ).mappings().one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Crop listing not found")
    return dict(row)
