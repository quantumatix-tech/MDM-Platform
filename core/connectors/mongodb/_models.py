from __future__ import annotations

import math
import re
import ssl
import traceback
from ipaddress import IPv6Address
from typing import Any

from core.audit_logger import audit_log, safe_error_text
from core.connectors.base import validate_identifier
from core.driver_installer import ensure_driver
from core.retry import retry_with_backoff


class MongoDBCDCUnsupportedError(RuntimeError):
    """Raised when native MongoDB CDC is requested while it is disabled."""


class MongoConnectionError(RuntimeError):
    """Sanitized connection diagnostic, safe for the retry log and CLI."""


class _TransientConnectionError(MongoConnectionError):
    pass


def _text(config: dict[str, Any], key: str) -> str:
    value = config.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _valid_host(host: Any) -> bool:
    if not isinstance(host, str):
        return False
    if ":" in host:
        if host.startswith("[") != host.endswith("]"):
            return False
        try:
            IPv6Address(host.removeprefix("[").removesuffix("]"))
        except ValueError:
            return False
        return "%" not in host  # PyMongo expects an unscoped host literal
    return re.fullmatch(r"[a-zA-Z0-9._-]+", host) is not None


def _integer(config: dict[str, Any], key: str, default: int, minimum: int) -> int:
    value = config.get(key, default)
    if type(value) is not int or value < minimum:
        raise ValueError(f"{key} must be an integer >= {minimum}")
    return value


def _connection_options(config: dict[str, Any], *, resolved: bool = True) -> dict[str, Any]:
    host = _text(config, "host")
    if not _valid_host(host):
        raise ValueError("host must be a single hostname or IP address")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = _integer(config, "port", 27017, 1)
    if port > 65535:
        raise ValueError("port must be between 1 and 65535")
    validate_identifier(_text(config, "database"), "database")
    timeout = _integer(config, "connection_timeout", 10, 1) * 1000
    tls = config.get("ssl", True)
    if not isinstance(tls, bool):
        raise TypeError("ssl must be a boolean")
    options = {
        "host": host,
        "port": port,
        "tls": tls,
        "connectTimeoutMS": timeout,
        "serverSelectionTimeoutMS": timeout,
    }
    if "ssl_ca_cert" in config:
        if not tls:
            raise ValueError("ssl_ca_cert requires ssl: true")
        options["tlsCAFile"] = _text(config, "ssl_ca_cert")
    if any(key in config for key in ("username", "password", "password_secret", "auth_source")):
        options["username"] = _text(config, "username")
        if resolved or "password_secret" not in config:
            options["password"] = _text(config, "password")
        if "password_secret" in config:
            _text(config, "password_secret")
        if "auth_source" in config:
            options["authSource"] = _text(config, "auth_source")
    return options


def connection_error(
    config: dict[str, Any],
    role: str,
    operation: str,
    exc: Exception,
    *,
    reason: str | None = None,
    resolution: str | None = None,
    transient: bool = False,
    phase: str = "Connect",
    collection: str | None = None,
    modifications: str = "NONE",
    peer_database: str | None = None,
) -> MongoConnectionError:
    # Never render an unvalidated host: an accidentally pasted URI can contain credentials.
    host = config.get("host")
    port = config.get("port", 27017)
    lines = [
        f"[FAILED] MongoDB {role.upper()} {('Connection' if phase == 'Connect' else phase)}",
        f"Phase: {phase}",
        f"Endpoint: {role.upper()}",
        f"Host: {host if _valid_host(host) else '<invalid or missing>'}",
        f"Port: {port if type(port) is int else '<invalid>'}",
        f"Database: {config.get('database', '<missing>')}",
    ]
    if "auth_source" in config:
        lines.append(f"Authentication database: {config['auth_source']}")
    if collection is not None:
        lines.append(f"Collection: {collection}")
    if peer_database is not None:
        lines.append(f"SOURCE database: {peer_database}")
    lines.extend([f"Operation: {operation}", f"Error type: {type(exc).__name__}"])
    if getattr(exc, "code", None) is not None:
        lines.append(f"Error code: {exc.code}")
    # PyMongo can append the entire server response to the message.
    lines.append(f"Reason: {reason or str(exc).partition(', full error:')[0]}")
    frames = traceback.extract_tb(exc.__traceback__)
    if frames:
        frame = frames[-1]
        lines.append(f"Location: {frame.filename}:{frame.lineno} in {frame.name}")
    if resolution:
        lines.append(f"Suggested resolution: {resolution}")
    lines.extend([f"Target modifications: {modifications}", "Migration status: FAILED"])
    secrets = (config.get("password"),)
    message = "\n".join(safe_error_text(line, secrets) for line in lines)
    return (_TransientConnectionError if transient else MongoConnectionError)(message)


def close_client(client: Any, role: str) -> None:
    if client is not None:
        try:
            client.close()
        except Exception as exc:  # noqa: BLE001 - preserve original connection failure
            audit_log(
                phase="connection_cleanup",
                status="failed",
                details={
                    "engine": "mongodb",
                    "role": role,
                    "error_type": type(exc).__name__,
                },
            )


def _retry_settings(config):
    retries = _integer(config, "connection_max_retries", 3, 0)
    delay = config.get("connection_retry_delay", 1)
    if type(delay) not in (int, float) or not math.isfinite(delay) or delay < 0:
        raise ValueError("connection_retry_delay must be a finite number >= 0")
    return retries, delay


def validate_configuration(config, role):
    """Check both endpoint configurations before the orchestrator resolves secrets."""
    try:
        _connection_options(config, resolved=False)
        _retry_settings(config)
    except (TypeError, ValueError, OverflowError) as exc:
        raise connection_error(
            config,
            role,
            "Connection configuration",
            exc,
            resolution="Check the configured MongoDB endpoint options.",
        ) from None


def connect_database(config: dict[str, Any], role: str) -> tuple[Any, Any]:
    try:
        options = _connection_options(config)
        retries, delay = _retry_settings(config)
        ensure_driver("pymongo")
        from pymongo import MongoClient
        from pymongo.errors import ConnectionFailure
    except Exception as exc:  # noqa: BLE001 - sanitize before leaving the connector
        error = connection_error(
            config,
            role,
            "Connection configuration",
            exc,
            resolution="Check the endpoint configuration and PyMongo installation.",
        )
    else:
        error = None
    if error is not None:
        raise error

    @retry_with_backoff(
        max_retries=retries, base_delay=delay, jitter=False, retry_on=(_TransientConnectionError,)
    )
    def verify() -> tuple[Any, Any]:
        client = None
        operation = "Client construction"
        try:
            client = MongoClient(**options)
            operation = "Connection verification (ping)"
            db = client[config["database"]]
            db.command("ping")
            return client, db
        except Exception as exc:  # noqa: BLE001 - classify and sanitize before retry/audit
            close_client(client, role)
            message = str(exc).lower()
            # Server selection can wrap permanent TLS failures as network timeouts.
            tls_error = isinstance(exc, ssl.SSLError) or any(
                marker in message
                for marker in (
                    "certificate",
                    "hostname mismatch",
                    "ssl:",
                    "ssl handshake",
                    "tls alert",
                )
            )
            auth_error = (
                getattr(exc, "code", None) in (13, 18) or "authentication failed" in message
            )
            transient = isinstance(exc, ConnectionFailure) and not (tls_error or auth_error)
            if tls_error:
                resolution = "Verify the CA bundle, server certificate, hostname and TLS settings."
            elif auth_error:
                resolution = (
                    "Verify the username, password secret, authentication database and access."
                )
            elif transient:
                resolution = "Check server availability, host, port and network connectivity."
            else:
                resolution = "Check the reported error and connection settings."
            error = connection_error(
                config, role, operation, exc, transient=transient, resolution=resolution
            )
        raise error  # outside the handler: never chain the raw driver exception

    return verify()


def mongodb_cdc_validation_error(
    mode: str, source_type: str | None, target_type: str | None
) -> str | None:
    """Return the terminal error for an unsupported native MongoDB CDC request."""
    if mode not in {"cdc-incremental", "cdc-continuous"}:
        return None
    roles = []
    if source_type == "mongodb":
        roles.append("source")
    if target_type == "mongodb":
        roles.append("target")
    if not roles:
        return None
    return "\n".join(
        [
            "[FAILED] Migration Mode Validation",
            "Engine: MongoDB",
            f"Requested mode: {mode}",
            f"Endpoint role: {' and '.join(roles)}",
            "Reason: MongoDB currently supports FULL migration only.",
            "Resolution: Run the migration using --mode full.",
            "No database changes were performed.",
        ]
    )


def reject_mongodb_cdc(mode: str, source_type: str | None, target_type: str | None) -> None:
    message = mongodb_cdc_validation_error(mode, source_type, target_type)
    if message:
        raise MongoDBCDCUnsupportedError(message)
