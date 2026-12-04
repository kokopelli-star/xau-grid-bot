import hmac
import math
import re
from pathlib import Path
from fastapi import FastAPI, HTTPException
import uvicorn
from bot_logging import get_logger

logger = get_logger("server")
MIN_TOKEN_LENGTH = 32


class TokenError(RuntimeError):
    pass


def load_token(path):
    """Read the shared webhook secret from a local, gitignored file."""
    try:
        token = Path(path).read_text(encoding='utf-8').strip()
    except OSError:
        raise TokenError('Webhookトークンファイルを読めません。') from None
    # URL-safe characters only, so the token can be embedded in Pine's JSON string as-is.
    if not re.fullmatch(r'[A-Za-z0-9_-]{%d,}' % MIN_TOKEN_LENGTH, token):
        raise TokenError(f'Webhookトークンは英数字・_・-のみで{MIN_TOKEN_LENGTH}文字以上にしてください。')
    return token


# --- Webhook受信サーバー ---
class TradingServer:
    def __init__(self, state, token):
        if not token:
            raise TokenError('Webhookトークンが未設定です。')
        self.app = FastAPI()
        self.state = state
        self.token = token.encode('utf-8')
        self.app.post("/webhook")(self.webhook)

    async def webhook(self, data: dict):
        # TradingView cannot send custom headers, so the secret travels in the body.
        # Supports both v4 envelope ({"auth_token": ..., "payload": {...}}) and legacy flat JSON.
        is_envelope = "auth_token" in data
        supplied = data.get("auth_token") if is_envelope else data.get("token")
        if not isinstance(supplied, str) or not hmac.compare_digest(supplied.encode('utf-8'), self.token):
            logger.warning("[Webhook Rejected] 認証失敗")
            raise HTTPException(status_code=401, detail="unauthorized")

        if is_envelope:
            raw_payload = data.get("payload")
            if not isinstance(raw_payload, dict):
                raise HTTPException(status_code=400, detail="payload required")
            payload = {k: v for k, v in raw_payload.items() if k not in ("token", "auth_token")}
        else:
            payload = {k: v for k, v in data.items() if k not in ("token", "auth_token")}

        logger.info(f"[Webhook Received] POST data: {payload}")

        # v4 PineScript sends zone / entry / cancel / zone_filtered events.
        # Only "zone" events trigger a new grid placement.
        if "event" in payload:
            event = payload.get("event")
            if event != "zone":
                return {
                    "status": "ignored",
                    "event": str(event)
                }

        min_raw = payload["zone_min"] if "zone_min" in payload else payload.get("min")
        max_raw = payload["zone_max"] if "zone_max" in payload else payload.get("max")
        if min_raw is None or max_raw is None:
            raise HTTPException(status_code=400, detail="min/max required")
        try:
            min_p = float(min_raw)
            max_p = float(max_raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="min/max required") from None
        if not (math.isfinite(min_p) and math.isfinite(max_p)):
            raise HTTPException(status_code=400, detail="min/max must be finite")

        if "trade_dir" in payload:
            direction = str(payload.get("trade_dir", "")).lower()
            if direction not in ("buy", "sell"):
                raise HTTPException(status_code=400, detail="trade_dir must be buy or sell")
        else:
            direction = str(payload.get("direction", "buy")).lower()
            if direction not in ("buy", "sell"):
                direction = "buy"

        self.state.update_zone(min_p, max_p, direction)
        return {
            "status": "received",
            "direction": direction,
            "zone": [min_p, max_p]
        }


    def run(self):
        # Loopback only: public ingress (Tailscale Funnel) proxies to 127.0.0.1.
        uvicorn.run(self.app, host="127.0.0.1", port=8000, ws="none")
