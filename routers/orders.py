from fastapi import APIRouter,Depends,HTTPException, status, Header
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
import schemas
from database import get_db
import models 
from security import get_current_user
from decimal import Decimal
from cache import redis_client
import stripe
from config import settings
from typing import Annotated
from pydantic import StringConstraints
from datetime import datetime, timedelta, timezone
import logging


logger=logging.getLogger(__name__)


stripe.api_key = settings.stripe_secret_key

router = APIRouter(prefix = "/orders", tags=["orders"])

def order_request_comparison(incoming_order_items: dict, existing_order_items: dict):
    if len(incoming_order_items) != len(existing_order_items):
        return False
    for item in incoming_order_items:
        if item not in existing_order_items or incoming_order_items[item] != existing_order_items[item]:
            return False
    return True

IdempotencyKey = Annotated[str,StringConstraints(min_length=8, max_length=36,strip_whitespace=True), Header(alias="Idempotency-Key")]

@router.post("/", response_model = schemas.OrderResponse, status_code = status.HTTP_201_CREATED)
def create_order(
    order: schemas.OrderCreate,
    idempotency_key: IdempotencyKey,
    db: Session = Depends(get_db),
    current_user: models.Users = Depends(get_current_user),
):
    try:
        new_order =  models.Order(
            user_id = current_user.id,
            total_amount = Decimal("0"),
            idempotency_key = idempotency_key,
            reserved_until= datetime.now(timezone.utc)+timedelta(minutes=settings.order_reservation_minutes),
        )
        db.add(new_order)
        db.flush()
        incoming_order_items = {}
        for item in order.items:
            incoming_order_items[item.product_id] = incoming_order_items.get(item.product_id, 0) + item.quantity
        incoming_order_items = dict(sorted(incoming_order_items.items()))
    
        total = Decimal("0")
        order_items=[]
        for product_id in incoming_order_items:
            product = db.query(models.Products).filter(models.Products.id == product_id).with_for_update().first()
            if not product:
                raise HTTPException(status_code = status.HTTP_404_NOT_FOUND, detail = f"Product {product_id} not found")
            if product.stock<incoming_order_items[product_id]:
                raise HTTPException(status_code = status.HTTP_409_CONFLICT, detail = f"Insufficient stock for {product.name}. Available {product.stock}")
            product.stock-=incoming_order_items[product_id]
            total+= product.price * incoming_order_items[product_id]
            order_items.append(models.OrderItem(
                product_id = product_id,
                quantity = incoming_order_items[product_id],
                price_at_purchase = product.price
            ))
        new_order.items = order_items
        new_order.total_amount = total
        new_order.reserved_until= datetime.now(timezone.utc)+timedelta(minutes=settings.order_reservation_minutes)
        # db.add(new_order)
        db.commit()
        db.refresh(new_order)
        logger.info(f"Order: {new_order.id} created successfully")
    except IntegrityError:
        db.rollback()
        existing_order = db.query(models.Order).filter(models.Order.user_id == current_user.id, models.Order.idempotency_key == idempotency_key).first()
        if existing_order:
            incoming_order_items = {}
            for item in order.items:
                incoming_order_items[item.product_id] = incoming_order_items.get(item.product_id, 0) + item.quantity
            existing_order_items = {}
            for item in existing_order.items:
                existing_order_items[item.product_id] = existing_order_items.get(item.product_id, 0) + item.quantity
            if order_request_comparison(incoming_order_items, existing_order_items):
                return existing_order
            raise HTTPException(status_code = status.HTTP_409_CONFLICT, detail = "Order with the same idempotency key already exists with different items") 
        raise HTTPException(status_code = status.HTTP_409_CONFLICT, detail="Data could not be processed due to data conflict")
    except HTTPException:
        db.rollback()
        raise
    except Exception: 
        db.rollback()
        logger.exception("Unknown error")
        raise HTTPException(status_code = 500, detail = "Order could not be processed")
    db.refresh(new_order)
    try:
        keys = [f"products:{item.product_id}" for item in order.items]
        keys.append("products:all")
        redis_client.delete(*keys)
    except Exception:
        logger.warning("Existing cache for products is not cleared properly")
        pass # stale stock self-heals at TTL if Redis is down
    return new_order

@router.get("/", response_model = list[schemas.OrderResponse])
def list_my_orders(db: Session = Depends(get_db), current_user: models.Users = Depends(get_current_user)):
    return db.query(models.Order).filter(models.Order.user_id == current_user.id).all()

@router.get("/{order_id}", response_model = schemas.OrderResponse)
def get_order(order_id: int, db: Session = Depends(get_db), current_user: models.Users = Depends(get_current_user)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()

    if not order:
        raise HTTPException(status_code = status.HTTP_404_NOT_FOUND, detail= f"Order not found")

    if order.user_id != current_user.id and current_user.role!="admin":
        raise HTTPException(status_code = status.HTTP_403_FORBIDDEN, detail = f"You are not authorized to view this order")

    return order

@router.post("/{order_id}/pay",response_model=schemas.PaymentIntentResponse)
def pay_order(order_id: int, db: Session = Depends(get_db), current_user: models.Users = Depends(get_current_user)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()

    if not order:
        raise HTTPException(status_code = status.HTTP_404_NOT_FOUND, detail = f"Order not found")

    if order.user_id != current_user.id:
        raise HTTPException(status_code = status.HTTP_403_FORBIDDEN, detail = f"You are not authorized to pay for this order")

    if order.status != models.OrderStatus.pending:
        raise HTTPException(status_code = status.HTTP_409_CONFLICT, detail = f"Order cannot be paid as it is not pending")

    amount = int(order.total_amount * 100)

    try:
        intent = stripe.PaymentIntent.create(amount=amount, currency = "usd", automatic_payment_methods={
        "enabled": True,
        "allow_redirects": "never"
    }, metadata={"order_id": order.id})
    except Exception as e:
        print(str(e))
        raise HTTPException(status_code = status.HTTP_502_BAD_GATEWAY, detail = f"Payment gateway error")

    order.payment_intent_id = intent.id
    db.commit()
    return {"client_secret": intent.client_secret}
    
    
    