import os
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html import escape

import requests

RESEND_API_KEY = os.getenv("RESEND_API_KEY")
FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL")
TO_EMAIL = os.getenv("FLORICULTURA_EMAIL")

RESEND_URL = "https://api.resend.com/emails"


def send_email(subject: str, html: str):
    if not RESEND_API_KEY or not FROM_EMAIL or not TO_EMAIL:
        raise Exception("Resend não configurado corretamente")

    response = _post_email(TO_EMAIL, subject, html)
    if response.status_code not in [200, 201]:
        raise Exception(f"Erro Resend: {response.text}")

    return response.json()


def _post_email(recipient: str, subject: str, html: str, **request_options):
    payload = {
        "from": FROM_EMAIL,
        "to": [recipient],
        "subject": subject,
        "html": html,
    }

    headers = {
        "Authorization": f"Bearer {RESEND_API_KEY}",
        "Content-Type": "application/json",
    }

    return requests.post(
        RESEND_URL,
        json=payload,
        headers=headers,
        timeout=15,
        **request_options,
    )


def format_payment_email(payment: dict) -> str:
    items = payment.get("additional_info", {}).get("items", [])
    meta = payment.get("metadata", {})

    html = f"""
    <h2>🌸 Novo Pedido Confirmado – Valle das Flores</h2>

    <p><strong>ID do pedido:</strong> {payment.get("id")}</p>
    <p><strong>Método de pagamento:</strong> {payment.get("payment_method_id")}</p>

    <h3>📦 Itens</h3>
    <ul>
    """

    for item in items:
        html += f"""
        <li>
            <strong>{item.get("title")}</strong><br/>
            Quantidade: {item.get("quantity")}<br/>
            Valor: R$ {item.get("unit_price")}
        </li>
        """

    html += "</ul>"

    if meta.get("tribute"):
        html += f"""
        <h3>🕊️ Mensagem de homenagem</h3>
        <p>{meta.get("tribute")}</p>
        """

    html += f"""
    <h3>👤 Cliente</h3>
    <p>
        Nome: {meta.get("customer_name")}<br/>
        Telefone: {meta.get("customer_phone")}<br/>
        Data desejada: {meta.get("customer_date")}
    </p>
    """

    if meta.get("delivery_period") == "retiradanaloja":
        html += "<p><strong>🏪 Retirada na loja</strong></p>"
    else:
        html += f"""
        <h3>📍 Endereço de entrega</h3>
        <p>
            {meta.get("street")}, {meta.get("number")}<br/>
            {meta.get("neighborhood")} – CEP {meta.get("cep")}
        </p>
        """

    html += f"""
    <h3>💰 Total</h3>
    <p><strong>R$ {payment.get("transaction_amount")}</strong></p>
    """

    return html


def _order_line(label: str, value: str | int | None) -> str:
    if value is None or not str(value).strip():
        return ""
    return f"<p><strong>{label}:</strong> {escape(str(value))}</p>"


def _order_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _format_brl(value: Decimal | None) -> str:
    if value is None:
        return ""
    amount = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    integer, fraction = f"{amount:,.2f}".split(".")
    return f"R$ {integer.replace(',', '.')},{fraction}"


def format_totem_order_email(order: dict) -> str:
    """Renderiza o e-mail administrativo de um pedido do totem já persistido."""
    methods = {"pix": "PIX", "credit_card": "Cartão de crédito", "debit_card": "Cartão de débito"}
    payment_status = "Confirmado" if order.get("payment_status") == "paid" else None
    sections = [
        "<h2>Pedido do Totem – Valle das Flores</h2>",
        _order_line("ID do pedido", order.get("payment_id")),
        _order_line("Origem", "Totem"),
        _order_line("Meio de pagamento", methods.get(order.get("payment_method"))),
        _order_line("Pagamento", payment_status),
    ]

    buyer_details = [
        _order_line("Nome", order.get("customer_name")),
        _order_line("Telefone", order.get("customer_phone")),
        _order_line("Salão", order.get("hall")),
    ]
    if any(buyer_details):
        sections.extend(["<h3>Comprador e salão</h3>", *buyer_details])

    tribute = order.get("tribute")
    if isinstance(tribute, str) and tribute.strip():
        sections.extend(["<h3>Mensagem de homenagem</h3>", f"<p>{escape(tribute)}</p>"])

    items = order.get("items") or []
    if items:
        sections.extend([
            "<h3>Produtos</h3>",
            '<table cellpadding="6"><thead><tr>'
            '<th scope="col">Produto</th><th scope="col">Quantidade</th>'
            '<th scope="col">Preço unitário</th><th scope="col">Subtotal</th>'
            "</tr></thead><tbody>",
        ])
        for item in items:
            title = escape(str(item.get("title") or ""))
            quantity = _order_decimal(item.get("quantity"))
            unit_price = _order_decimal(item.get("unit_price"))
            subtotal = unit_price * quantity if unit_price is not None and quantity is not None else None
            quantity_text = format(quantity, "f").replace(".", ",") if quantity is not None else ""
            sections.append(
                f"<tr><td>{title}</td><td>{quantity_text}</td>"
                f"<td>{_format_brl(unit_price)}</td><td>{_format_brl(subtotal)}</td></tr>"
            )
        sections.append("</tbody></table>")

    sections.append(_order_line("Total do pedido", _format_brl(_order_decimal(order.get("total")))))
    return "\n".join(section for section in sections if section)
