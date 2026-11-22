import argparse
import json
import os
import re
import signal
import socket
import sys
from collections import Counter
from collections.abc import Callable
from time import monotonic, sleep
from uuid import uuid4

from google.api_core.exceptions import GoogleAPICallError
from google.auth.credentials import AnonymousCredentials
from google.auth.exceptions import GoogleAuthError
from google.cloud.firestore import Client, FieldFilter

from .services import email_resend, whatsapp_zapi
from .services.firebase import get_firestore
from .services.notification_adapters import build_notification_processor
from .services.notification_processor import (
    NotificationProcessor,
    PermanentNotificationFailure,
    RetryableNotificationFailure,
)
from .services.totem_notifications import _normalize_email


EMULATOR_PROJECT = "demo-totem-notifications"
QUERY_TIMEOUT = 5.0
MAX_LIMIT = 100
TASK_STATES = ("pending", "processing", "accepted", "delivered", "blocked", "failed", "uncertain")
SIMULATION_OUTCOMES = ("accepted", "transient", "permanent", "uncertain")
SIMULATED_ADMIN_EMAIL = "admin@example.test"
POLL_INTERVAL = 10.0
RESERVATION_INTERVAL = 60.0
REAL_WORKER_FLAG = "TOTEM_NOTIFICATION_WORKER_ENABLED"
REAL_WORKER_PROJECT = "TOTEM_NOTIFICATION_FIRESTORE_PROJECT"


class WorkerConfigurationError(Exception):
    """Startup was blocked before the worker could process tasks."""


def _real_client() -> Client:
    if os.getenv(REAL_WORKER_FLAG, "").strip().lower() != "true":
        raise WorkerConfigurationError(f"O modo real requer {REAL_WORKER_FLAG}=true.")
    if "FIRESTORE_EMULATOR_HOST" in os.environ:
        raise WorkerConfigurationError("Remova FIRESTORE_EMULATOR_HOST para usar o modo real.")

    required = {
        REAL_WORKER_PROJECT: os.getenv(REAL_WORKER_PROJECT),
        "FIREBASE_SERVICE_ACCOUNT": os.getenv("FIREBASE_SERVICE_ACCOUNT"),
        "RESEND_API_KEY": email_resend.RESEND_API_KEY,
        "RESEND_FROM_EMAIL": email_resend.FROM_EMAIL,
        "FLORICULTURA_EMAIL": email_resend.TO_EMAIL,
        "ZAPI_INSTANCE_ID": whatsapp_zapi.INSTANCE_ID,
        "ZAPI_INSTANCE_TOKEN": whatsapp_zapi.INSTANCE_TOKEN,
        "ZAPI_CLIENT_TOKEN": whatsapp_zapi.CLIENT_TOKEN,
    }
    missing = [name for name, value in required.items() if not value or not value.strip()]
    if missing:
        raise WorkerConfigurationError("Configurações obrigatórias ausentes: " + ", ".join(missing))
    if not _normalize_email(email_resend.TO_EMAIL):
        raise WorkerConfigurationError("FLORICULTURA_EMAIL deve conter um único endereço válido.")

    project = required[REAL_WORKER_PROJECT]
    try:
        account = json.loads(required["FIREBASE_SERVICE_ACCOUNT"])
    except ValueError:
        raise WorkerConfigurationError("FIREBASE_SERVICE_ACCOUNT deve conter JSON válido.") from None
    if not isinstance(account, dict) or account.get("project_id") != project:
        raise WorkerConfigurationError(f"O projeto da credencial deve corresponder a {REAL_WORKER_PROJECT}.")

    try:
        db = get_firestore()
    except Exception:
        raise WorkerConfigurationError("Não foi possível inicializar o Firestore.") from None
    if db.project != project or db._emulator_host is not None:
        db.close()
        raise WorkerConfigurationError("O Firestore inicializado não corresponde ao projeto autorizado.")
    return db


def _emulator_client() -> Client:
    host = os.getenv("FIRESTORE_EMULATOR_HOST", "")
    with socket.create_connection(("127.0.0.1", _emulator_port(host)), timeout=2):
        pass
    db = Client(project=EMULATOR_PROJECT, credentials=AnonymousCredentials())
    if db._emulator_host != host:
        db.close()
        raise ValueError("O cliente não está conectado ao emulador esperado.")
    return db


def _emulator_port(host: str) -> int:
    match = re.fullmatch(r"127\.0\.0\.1:([1-9][0-9]{0,4})", host)
    if match is None or int(match[1]) > 65535:
        raise ValueError("Configure FIRESTORE_EMULATOR_HOST como 127.0.0.1:<porta>.")
    return int(match[1])


def inspect_queue(db, *, limit: int = 20) -> dict:
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"O limite deve estar entre 1 e {MAX_LIMIT}.")

    processor = NotificationProcessor(db, senders={}, admin_email=None)
    eligible = processor.eligible_task_ids(limit, timeout=QUERY_TIMEOUT)
    return {
        "mode": "dry-run",
        "limit": limit,
        "eligible_in_round": len(eligible),
        "counts_by_status": _counts_by_status(db),
    }


def _counts_by_status(db) -> dict[str, int]:
    collection = db.collection("notification_tasks")
    counts = {}
    for state in TASK_STATES:
        query = collection.where(filter=FieldFilter("status", "==", state))
        count = query.count().get(retry=None, timeout=QUERY_TIMEOUT)
        counts[state] = int(count[0][0].value)

    return counts


def _simulated_sender(outcome: str):
    def send(_recipient: str, _message: str) -> str:
        if outcome == "transient":
            raise RetryableNotificationFailure()
        if outcome == "permanent":
            raise PermanentNotificationFailure()
        if outcome == "uncertain":
            raise TimeoutError()
        return f"simulated-{uuid4().hex}"
    return send


def _simulation_processor(db, *, limit: int, outcome: str) -> NotificationProcessor:
    host = os.getenv("FIRESTORE_EMULATOR_HOST", "")
    _emulator_port(host)
    if db.project != EMULATOR_PROJECT or db._emulator_host != host:
        raise ValueError("A simulação exige o projeto fictício no emulador local.")
    if not 1 <= limit <= MAX_LIMIT or outcome not in SIMULATION_OUTCOMES:
        raise ValueError("Parâmetros de simulação inválidos.")

    sender = _simulated_sender(outcome)
    return NotificationProcessor(
        db, senders={"email": sender, "whatsapp": sender}, admin_email=SIMULATED_ADMIN_EMAIL
    )


def _process_round(
    processor: NotificationProcessor, limit: int, should_stop: Callable[[], bool] | None = None
) -> tuple[int, Counter]:
    eligible = processor.eligible_task_ids(limit, timeout=QUERY_TIMEOUT)
    results = Counter()
    for task_id in eligible:
        if should_stop is not None and should_stop():
            break
        results[processor.process(task_id) or "skipped"] += 1
    return len(eligible), results


def _simulate_queue(db, *, limit: int, outcome: str) -> dict:
    processor = _simulation_processor(db, limit=limit, outcome=outcome)
    eligible_count, results = _process_round(processor, limit)
    return {
        "mode": "simulate-processing",
        "simulated_outcome": outcome,
        "limit": limit,
        "eligible_in_round": eligible_count,
        "results": dict(results),
        "counts_by_status": _counts_by_status(db),
    }


def _continuous_simulation(
    db, *, limit: int, outcome: str, poll_interval: float, reservation_interval: float, max_rounds: int | None
) -> dict:
    processor = _simulation_processor(db, limit=limit, outcome=outcome)
    summary = _run_continuous(
        processor, limit=limit, poll_interval=poll_interval,
        reservation_interval=reservation_interval, max_rounds=max_rounds,
    )
    return {"mode": "simulate-continuous", "simulated_outcome": outcome, **summary}


def _run_continuous(
    processor: NotificationProcessor, *, limit: int, poll_interval: float,
    reservation_interval: float, max_rounds: int | None = None
) -> dict:
    stopping = False

    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    handlers = {sig: signal.signal(sig, request_stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    rounds = 0
    totals = Counter()
    expired_total = 0
    next_poll = next_expiration = monotonic()
    try:
        while not stopping:
            if monotonic() >= next_poll:
                eligible, results = _process_round(processor, limit, lambda: stopping)
                rounds += 1
                totals.update(results)
                print(json.dumps({
                    "event": "round",
                    "round": rounds,
                    "eligible_in_round": eligible,
                    "results": dict(results),
                }, sort_keys=True), flush=True)
                productive = sum(results.values()) > results["skipped"]
                next_poll = monotonic() + (0 if eligible == limit and productive else poll_interval)

            if not stopping and monotonic() >= next_expiration:
                expired_total += processor.expire_reservations(limit, timeout=QUERY_TIMEOUT)
                next_expiration = monotonic() + reservation_interval

            if max_rounds is not None and rounds >= max_rounds:
                break
            # Keep the signal handler lock-free and bound shutdown delay while idle.
            wait = min(next_poll, next_expiration) - monotonic()
            if not stopping and wait > 0:
                sleep(min(wait, 0.2))
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)

    return {
        "rounds": rounds,
        "results": dict(totals),
        "expired_reservations": expired_total,
        "stopped_by_signal": stopping,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Consulta ou executa a fila de notificações do totem.")
    parser.add_argument("--limit", type=int, default=20, help=f"Máximo de tarefas elegíveis (1–{MAX_LIMIT}).")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--simulate-processing", action="store_true", help="Processa uma rodada com envios falsos.")
    modes.add_argument("--simulate-continuous", action="store_true", help="Processa rodadas com envios falsos.")
    modes.add_argument("--run-real", action="store_true", help=f"Executa a fila real com {REAL_WORKER_FLAG}=true.")
    parser.add_argument("--outcome", choices=SIMULATION_OUTCOMES, help="Resultado falso; padrão: accepted.")
    parser.add_argument("--poll-interval", type=float, help="Intervalo ocioso em segundos; padrão: 10.")
    parser.add_argument("--reservation-interval", type=float, help="Intervalo de verificação de reservas; padrão: 60.")
    parser.add_argument("--max-rounds", type=int, help="Limite opcional de rodadas contínuas.")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= MAX_LIMIT:
        parser.error(f"--limit deve estar entre 1 e {MAX_LIMIT}.")
    if args.outcome and not (args.simulate_processing or args.simulate_continuous):
        parser.error("--outcome requer um modo de simulação.")
    if not args.simulate_continuous and any(
        value is not None for value in (args.poll_interval, args.reservation_interval, args.max_rounds)
    ):
        parser.error("Os intervalos e --max-rounds requerem --simulate-continuous.")
    if args.poll_interval is not None and not 0.1 <= args.poll_interval <= 300:
        parser.error("--poll-interval deve estar entre 0,1 e 300 segundos.")
    if args.reservation_interval is not None and not 0.1 <= args.reservation_interval <= 3600:
        parser.error("--reservation-interval deve estar entre 0,1 e 3600 segundos.")
    if args.max_rounds is not None and not 1 <= args.max_rounds <= 10000:
        parser.error("--max-rounds deve estar entre 1 e 10000.")

    try:
        db = _real_client() if args.run_real else _emulator_client()
        try:
            if args.run_real:
                summary = {"mode": "real", **_run_continuous(
                    build_notification_processor(db), limit=args.limit,
                    poll_interval=POLL_INTERVAL, reservation_interval=RESERVATION_INTERVAL,
                )}
            elif args.simulate_continuous:
                summary = _continuous_simulation(
                    db, limit=args.limit, outcome=args.outcome or "accepted",
                    poll_interval=args.poll_interval or POLL_INTERVAL,
                    reservation_interval=args.reservation_interval or RESERVATION_INTERVAL,
                    max_rounds=args.max_rounds,
                )
            elif args.simulate_processing:
                summary = _simulate_queue(db, limit=args.limit, outcome=args.outcome or "accepted")
            else:
                summary = inspect_queue(db, limit=args.limit)
        finally:
            db.close()
    except WorkerConfigurationError as error:
        print(str(error), file=sys.stderr)
        return 1
    except ValueError:
        print("Configuração inválida. Use FIRESTORE_EMULATOR_HOST=127.0.0.1:<porta>.", file=sys.stderr)
        return 1
    except (OSError, GoogleAPICallError, GoogleAuthError):
        target = "Firestore" if args.run_real else "Firestore Emulator"
        print(f"Não foi possível concluir a rodada no {target}.", file=sys.stderr)
        return 1

    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
