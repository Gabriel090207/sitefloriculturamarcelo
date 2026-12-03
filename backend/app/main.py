import asyncio
import json
from decimal import Decimal
from pathlib import Path
from fastapi import BackgroundTasks, FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import List, Optional

from dotenv import load_dotenv
load_dotenv()



from .services.mercado_pago import (
    create_pix_payment,
    create_card_payment,
    get_payment_by_id
)

from .services.email_resend import (
    TO_EMAIL,
    send_email,
    format_payment_email
)
from .services.totem_notifications import persist_totem_order, totem_notification_queue_enabled
from .services.totem_direct_notifications import plan_totem_notifications, send_totem_notifications

from .services.whatsapp_zapi import (
    send_whatsapp_message_to,
    format_customer_message
)


from app.services.firebase import get_firestore
from datetime import datetime



app = FastAPI(title="Valle das Flores API", version="1.0.0")

# =====================================================
# 🔒 CONTROLE ANTI-DUPLICAÇÃO (WEBHOOK)
# =====================================================
PROCESSED_PAYMENTS = set()

# =====================================================
# CORS
# =====================================================
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost:3000",
        "https://vallesdasflores.netlify.app",
        "https://floriculturavalledasfloresbackend.onrender.com",
        "http://floriculturavalledasflores.com.br",
        "https://floriculturavalledasflores.com.br",
        "http://painel.floriculturavalledasflores.com.br",
        "https://painel.floriculturavalledasflores.com.br"
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# =====================================================
# HEALTH
# =====================================================
@app.get("/health")
def health():
    return {"status": "ok"}

# =====================================================
# MODELS
# =====================================================
class Item(BaseModel):
    id: str
    name: str
    quantity: int
    price: float


class CheckoutRequest(BaseModel):
    items: List[Item]
    delivery_period: str
    payment_method: str
    total: float

    customer_name: str
    customer_phone: str
    customer_date: str
    customer_street: str
    customer_number: str
    customer_neighborhood: str
    customer_cep: str
    tribute: Optional[str] = None

TOTEM_PIX_MAX_QUANTITY = 100
TOTEM_CATALOG_PATH = Path(__file__).resolve().parent / "data" / "totem_catalog.json"
TOTEM_PIX_DESCRIPTION = "Pedido Totem Valle das Flores"


class TotemOrderItem(BaseModel):
    id: str
    name: str
    quantity: int = Field(strict=True, ge=1, le=TOTEM_PIX_MAX_QUANTITY)
    price: Decimal


class TotemOrderRequest(BaseModel):
    items: List[TotemOrderItem] = Field(min_length=1, max_length=TOTEM_PIX_MAX_QUANTITY)
    total: Decimal

    customer_name: str
    customer_phone: str
    cpf: str
    hall: str
    tribute: Optional[str] = None


class TotemCheckoutRequest(TotemOrderRequest):
    payment_method: str


class TotemCardRequest(TotemOrderRequest):
    token: str = Field(min_length=1)
    installments: int = Field(strict=True, ge=1)
    payment_method_id: str = Field(min_length=1)
    issuer_id: Optional[int] = None
# =====================================================
# CHECKOUT PIX
# =====================================================
@app.post("/checkout")
def checkout(data: CheckoutRequest):
    if data.payment_method == "pix":
        pix = create_pix_payment(
            amount=data.total,
            description="Pedido Valle das Flores",
            items=data.items,
            metadata={
                "customer_name": data.customer_name,
                "customer_phone": data.customer_phone,
                "customer_date": data.customer_date,
                "delivery_period": data.delivery_period,
                "street": data.customer_street,
                "number": data.customer_number,
                "neighborhood": data.customer_neighborhood,
                "cep": data.customer_cep,
                "tribute": data.tribute or ""
            }
        )

        return {
            "payment_method": "pix",
            "payment": pix
        }

    return {"message": "Método de pagamento não implementado"}


# =====================================================
# PAGAMENTO CARTÃO
# =====================================================
@app.post("/pay/card")
def pay_card(data: dict):
    try:
        return create_card_payment(
            token=data["token"],
            amount=float(data["total"]),
            installments=int(data.get("installments", 1)),
            email=data["email"],
            cpf=data["cpf"],
            payment_method_id=data.get("payment_method_id"),
            issuer_id=data.get("issuer_id"),
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

# =====================================================
# WEBHOOK MERCADO PAGO
# =====================================================
from datetime import datetime
from app.services.firebase import get_firestore


@app.post("/webhook/mercadopago")
async def mercadopago_webhook(request: Request, background_tasks: BackgroundTasks):
    qp = dict(request.query_params)

    payment_id = qp.get("data.id")
    if not payment_id:
        return {"ignored": True}

    # 🔒 ignora duplicados
    if payment_id in PROCESSED_PAYMENTS:
        print("⚠️ PAGAMENTO JÁ PROCESSADO — IGNORANDO")
        return {"ignored": True}

    payment = get_payment_by_id(payment_id)

    status = payment.get("status")
    status_detail = payment.get("status_detail")

    print("💳 PAYMENT ID:", payment_id)
    print("📌 STATUS:", status)
    print("📌 DETAIL:", status_detail)

    if status == "approved" and status_detail == "accredited":

        print("✅ PAGAMENTO APROVADO — PROCESSANDO")

        # ==========================
        # 🔥 FIRESTORE — SALVAR PEDIDO
        # ==========================
        db = get_firestore()

        meta = payment.get("metadata", {})
        items = payment.get("additional_info", {}).get("items", [])

        order_data = {
            "payment_id": str(payment_id),

            # 💳 STATUS FINANCEIRO
            "payment_status": "paid",

            # 📦 STATUS OPERACIONAL
            "status": "Pendente",

            "customer_name": meta.get("customer_name"),
            "customer_phone": meta.get("customer_phone"),
            "delivery_date": meta.get("customer_date"),
            "delivery_period": meta.get("delivery_period"),

            "address": {
                "street": meta.get("street"),
                "number": meta.get("number"),
                "neighborhood": meta.get("neighborhood"),
                "cep": meta.get("cep"),
            },

            "items": items,
            "total": payment.get("transaction_amount"),
            "created_at": datetime.utcnow(),
        }

        origin = meta.get("order_origin")
        is_totem_pix = payment.get("payment_method_id") == "pix" and (
            origin == "totem"
            or (origin is None and payment.get("description") == TOTEM_PIX_DESCRIPTION)
        )
        payment_type = payment.get("payment_type_id")
        is_totem_card = origin == "totem" and payment_type in ("credit_card", "debit_card")
        if origin == "totem" or is_totem_pix:
            order_data["order_origin"] = "totem"
        if is_totem_pix:
            order_data["payment_method"] = "pix"
        elif is_totem_card:
            order_data["payment_method"] = payment_type

        if is_totem_card:
            order_data["items"] = [
                {key: item[key] for key in ("id", "title", "quantity", "unit_price") if key in item}
                for item in items
            ]
        if is_totem_pix or is_totem_card:
            for field in ("hall", "tribute"):
                value = meta.get(field)
                if isinstance(value, str) and value.strip():
                    order_data[field] = value

        use_queue = False
        direct_attempts = None
        if is_totem_pix or is_totem_card:
            use_queue = origin == "totem" and totem_notification_queue_enabled()
            if not use_queue:
                direct_attempts = plan_totem_notifications(order_data, TO_EMAIL)
            created = persist_totem_order(
                db, order_data, enqueue=use_queue, admin_email=TO_EMAIL,
                queue_enabled=use_queue, direct_attempts=direct_attempts,
            )
            if not created:
                PROCESSED_PAYMENTS.add(payment_id)
                return {"ignored": True}
        else:
            db.collection("orders").document(str(payment_id)).set(order_data)
        PROCESSED_PAYMENTS.add(payment_id)

        print("🔥 Pedido salvo no Firestore com sucesso")

        if use_queue:
            return {"received": True}
        if direct_attempts is not None:
            background_tasks.add_task(send_totem_notifications, db, order_data, direct_attempts)
            return {"received": True}

        # ==========================
        # 📧 EMAIL — FLORICULTURA
        # ==========================
        html = format_payment_email(payment)
        send_email(
            subject="🌸 Novo pedido confirmado – Valle das Flores",
            html=html
        )

        print("📧 Email enviado para floricultura")

        # ==========================
        # 💬 WHATSAPP — CLIENTE
        # ==========================
        customer_phone = meta.get("customer_phone")

        if customer_phone:
            print("⏳ Aguardando 45s para WhatsApp do cliente...")
            await asyncio.sleep(45)

            customer_message = format_customer_message(payment)
            send_whatsapp_message_to(customer_phone, customer_message)

            print("💬 WhatsApp enviado para o cliente")

    return {"received": True}


from fastapi import Body
from app.services.whatsapp_zapi import (
    send_whatsapp_message_to,
    format_order_finished_message,
    format_order_delivered_message
)

@app.put("/orders/{order_id}/status")
async def update_order_status(order_id: str, payload: dict = Body(...)):
    new_status = payload.get("status")

    if new_status not in ["Pendente", "Pronto", "Entregue"]:
        raise HTTPException(status_code=400, detail="Status inválido")

    db = get_firestore()
    ref = db.collection("orders").document(order_id)

    doc = ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")

    order = doc.to_dict()

    # Atualiza status
    ref.update({"status": new_status})

    customer_phone = order.get("customer_phone")

    # 🔔 DISPARO DE WHATSAPP
    if customer_phone:
        if new_status == "Pronto":
            message = format_order_finished_message(order)
            send_whatsapp_message_to(customer_phone, message)

        elif new_status == "Entregue":
            message = format_order_delivered_message(order)
            send_whatsapp_message_to(customer_phone, message)

    return {"success": True}


@app.get("/payment/status/{payment_id}")
def get_payment_status(payment_id: str):
    try:
        payment = get_payment_by_id(payment_id)
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail="Não foi possível consultar o status do pagamento"
        ) from exc

    payment_status = payment.get("status")
    if not isinstance(payment_status, str):
        raise HTTPException(
            status_code=502,
            detail="Resposta inválida ao consultar o status do pagamento"
        )

    db = get_firestore()
    doc = db.collection("orders").document(payment_id).get()

    return {
        "payment_status": payment_status,
        "order_ready": doc.exists
    }



def validate_totem_items(data: TotemOrderRequest, method: str) -> tuple[list[Item], int]:
    try:
        catalog = json.loads(TOTEM_CATALOG_PATH.read_text(encoding="utf-8"))
        products = {str(product["id"]): product for product in catalog["products"]}
        if (
            catalog["schema_version"] != 1
            or catalog["currency"] != "BRL"
            or not products
            or len(products) != len(catalog["products"])
        ):
            raise ValueError("Formato do catálogo inválido")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="Catálogo do totem indisponível.") from exc

    if sum(item.quantity for item in data.items) > TOTEM_PIX_MAX_QUANTITY:
        raise HTTPException(status_code=422, detail=f"O {method} do totem aceita até 100 unidades por pedido.")

    validated_items = []
    total_cents = 0
    for item in data.items:
        product = products.get(item.id)
        if product is None:
            raise HTTPException(status_code=422, detail="Produto indisponível no catálogo do totem.")

        price_cents = product.get("price_cents")
        name = product.get("name")
        if type(price_cents) is not int or price_cents <= 0 or not isinstance(name, str) or not name.strip():
            raise HTTPException(status_code=503, detail="Preço ou produto inválido no catálogo do totem.")
        official_price = Decimal(price_cents).scaleb(-2)
        if item.price != official_price:
            raise HTTPException(status_code=422, detail="O preço unitário informado diverge do catálogo do totem.")

        total_cents += price_cents * item.quantity
        validated_items.append(Item(id=item.id, name=name, quantity=item.quantity, price=float(official_price)))

    if data.total != Decimal(total_cents).scaleb(-2):
        raise HTTPException(status_code=422, detail="O total informado diverge dos preços do catálogo do totem.")

    return validated_items, total_cents


@app.post("/checkout-totem")
def checkout_totem(data: TotemCheckoutRequest):
    if data.payment_method == "pix":
        items, total_cents = validate_totem_items(data, "PIX")
        pix = create_pix_payment(
            amount=total_cents / 100,
            description=TOTEM_PIX_DESCRIPTION,
            items=items,
            metadata={
                "order_origin": "totem",
                "customer_name": data.customer_name,
                "customer_phone": data.customer_phone,
                "cpf": data.cpf,
                "hall": data.hall,
                "tribute": data.tribute or ""
            }
        )

        return {
            "payment_method": "pix",
            "payment": pix
        }

    return {"message": "Método de pagamento não implementado"}


@app.post("/pay/totem/card")
def pay_totem_card(data: TotemCardRequest):
    phone = "".join(char for char in data.customer_phone if char.isascii() and char.isdigit())
    if not data.customer_name.strip() or len(phone) != 11 or not data.hall.strip():
        raise HTTPException(status_code=422, detail="Informe nome, telefone com DDD e salão.")

    items, total_cents = validate_totem_items(data, "cartão")
    try:
        return create_card_payment(
            token=data.token,
            amount=total_cents / 100,
            installments=data.installments,
            email="cliente@valledasflores.com",
            cpf=data.cpf,
            payment_method_id=data.payment_method_id,
            issuer_id=data.issuer_id,
            items=items,
            metadata={
                "order_origin": "totem",
                "customer_name": data.customer_name.strip(),
                "customer_phone": phone,
                "hall": data.hall,
                "tribute": data.tribute or "",
            },
        )
    except Exception:
        raise HTTPException(status_code=502, detail="Não foi possível processar o cartão do totem.") from None
