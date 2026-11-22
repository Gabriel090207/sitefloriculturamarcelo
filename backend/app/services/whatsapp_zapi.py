import os
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from unicodedata import category

import requests

INSTANCE_ID = os.getenv("ZAPI_INSTANCE_ID")
INSTANCE_TOKEN = os.getenv("ZAPI_INSTANCE_TOKEN")
CLIENT_TOKEN = os.getenv("ZAPI_CLIENT_TOKEN")

BASE_URL = f"https://api.z-api.io/instances/{INSTANCE_ID}/token/{INSTANCE_TOKEN}"


# ======================================================
# ENVIO DE MENSAGEM
# ======================================================
def send_whatsapp_message_to(number: str, message: str):
    if not INSTANCE_ID or not INSTANCE_TOKEN or not CLIENT_TOKEN:
        raise Exception("Z-API não configurada corretamente")

    phone = "".join(filter(str.isdigit, number))
    if not phone.startswith("55"):
        phone = f"55{phone}"

    response = _post_text(phone, message)
    if response.status_code not in [200, 201]:
        raise Exception(f"Erro Z-API: {response.text}")

    return response.json()


def _post_text(phone: str, message: str, **request_options):
    url = f"{BASE_URL}/send-text"

    headers = {
        "Client-Token": CLIENT_TOKEN,
        "Content-Type": "application/json"
    }

    payload = {
        "phone": phone,
        "message": message
    }

    return requests.post(
        url,
        json=payload,
        headers=headers,
        timeout=15,
        **request_options,
    )


# ======================================================
# MENSAGEM — PAGAMENTO CONFIRMADO
# ======================================================
def format_customer_message(payment: dict) -> str:
    meta = payment.get("metadata", {})

    date = meta.get("customer_date", "")
    period = meta.get("delivery_period", "")

    message = "🌸 *Pedido confirmado!*\n\n"
    message += "Olá 😊\n"
    message += "Recebemos o pagamento do *seu pedido* com sucesso.\n\n"
    message += (
        "Seu pedido já está *em produção* "
        "e está sendo preparado com todo carinho 💗\n\n"
    )

    if date:
        message += f"📅 Data: {date}\n"
    if period:
        message += f"⏰ Entrega: {period}\n"

    message += "\nQualquer dúvida, estamos à disposição.\n"
    message += "Obrigado por escolher a *Valle das Flores* 💗"

    return message


# ======================================================
# MENSAGEM — PEDIDO FINALIZADO
# ======================================================
def format_order_finished_message(order: dict) -> str:
    customer_name = order.get("customer_name", "")
    delivery_date = order.get("delivery_date", "")
    delivery_period = order.get("delivery_period", "")

    is_pickup = delivery_period == "retiradanaloja"

    message = "🌸 *Seu pedido está pronto!* 🌸\n\n"
    message += f"Olá {customer_name} 😊\n\n"

    if is_pickup:
        message += (
            "Seu pedido foi *finalizado com sucesso* "
            "e já está *disponível para retirada na loja* 💐✨\n\n"
        )
        message += "📍 Você já pode vir buscar no horário de funcionamento.\n"

    else:
        message += (
            "Seu pedido foi *finalizado com sucesso* "
            "e está prontinho 💐✨\n\n"
        )
        if delivery_date:
            message += f"📅 Data da entrega: {delivery_date}\n"
        if delivery_period:
            message += f"⏰ Período: {delivery_period}\n"

        message += "\nEle será entregue conforme o combinado 💗\n"

    message += (
        "\nQualquer dúvida, estamos à disposição.\n"
        "Obrigado por escolher a *Valle das Flores* 🌷"
    )

    return message


# ======================================================
# MENSAGEM — PEDIDO ENTREGUE
# ======================================================
def format_order_delivered_message(order: dict) -> str:
    customer_name = order.get("customer_name", "")

    message = "🌸 *Pedido entregue!* 🌸\n\n"
    message += f"Olá {customer_name} 😊\n\n"
    message += (
        "Passando para avisar que seu pedido "
        "foi *entregue com sucesso* 💐✨\n\n"
    )
    message += (
        "Esperamos que você tenha gostado 💗\n"
        "Qualquer coisa, estamos sempre à disposição.\n\n"
        "*Valle das Flores* 🌷"
    )

    return message


def _totem_text(value: object) -> str:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return ""
    cleaned = "".join(" " if category(char) in ("Cc", "Cf") else char for char in str(value))
    return " ".join(cleaned.split())


def _totem_decimal(value: object) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _totem_brl(value: Decimal | None) -> str:
    if value is None:
        return ""
    amount = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    integer, fraction = f"{amount:,.2f}".split(".")
    return f"R$ {integer.replace(',', '.')},{fraction}"


def _totem_lines(fields: list[tuple[str, object]]) -> list[str]:
    return [f"{label}: {text}" for label, value in fields if (text := _totem_text(value))]


def _totem_items(order: dict, *, include_prices: bool) -> list[str]:
    lines = []
    for item in order.get("items") or []:
        title = _totem_text(item.get("title"))
        quantity = _totem_decimal(item.get("quantity"))
        details = [title] if title else []
        if quantity is not None:
            details.append(f"Quantidade: {format(quantity, 'f').replace('.', ',')}")
        if include_prices:
            unit_price = _totem_decimal(item.get("unit_price"))
            if unit_price is not None:
                details.append(f"Preço unitário: {_totem_brl(unit_price)}")
                if quantity is not None:
                    details.append(f"Subtotal: {_totem_brl(unit_price * quantity)}")
        if details:
            lines.append("- " + " | ".join(details))
    return ["", "Produtos:", *lines] if lines else []


def format_totem_admin_message(order: dict) -> str:
    """Formata os dados comerciais de um pedido persistido para a floricultura."""
    methods = {"pix": "PIX", "credit_card": "Cartão de crédito", "debit_card": "Cartão de débito"}
    method = methods.get(_totem_text(order.get("payment_method")))
    paid = order.get("payment_status") == "paid"
    lines = [
        "*Pedido do Totem – Valle das Flores*",
        *_totem_lines([
            ("Pedido", order.get("payment_id")),
            ("Origem", "Totem"),
            ("Meio de pagamento", method),
            ("Pagamento", "Confirmado" if paid else None),
            ("Comprador", order.get("customer_name")),
            ("Telefone", order.get("customer_phone")),
            ("Salão", order.get("hall")),
            ("Homenagem", order.get("tribute")),
        ]),
        *_totem_items(order, include_prices=True),
        *_totem_lines([("Total do pedido", _totem_brl(_totem_decimal(order.get("total"))))]),
    ]
    return "\n".join(lines)


def format_totem_customer_message(order: dict) -> str:
    """Formata a atualização do pedido para o comprador."""
    name = _totem_text(order.get("customer_name"))
    paid = order.get("payment_status") == "paid"
    lines = [f"Olá, {name}!" if name else "Olá!"]
    if paid:
        lines.append("Recebemos o pagamento do seu pedido.")
    lines.extend(_totem_lines([("Pedido", order.get("payment_id")), ("Salão", order.get("hall"))]))
    lines.extend(_totem_items(order, include_prices=False))
    lines.extend(_totem_lines([("Total do pedido", _totem_brl(_totem_decimal(order.get("total"))))]))
    if paid:
        lines.extend(["", "A Valle das Flores dará continuidade à preparação do seu pedido."])
    else:
        lines.extend(["", "A Valle das Flores dará continuidade à preparação após a confirmação do pagamento."])
    return "\n".join(lines)
