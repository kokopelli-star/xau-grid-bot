"""Fixed existing-terminal startup. Importing this module never initializes MT5."""
import argparse
import sys
import threading
from state import GridState
from executor import GridManager
from server import TradingServer, load_token
from terminal_binding import TerminalSpec, TerminalBinding, BindingError
from terminal_process import find_running_terminal
from bot_logging import get_logger, setup_logging
import MetaTrader5 as mt5

logger = get_logger("main")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--terminal-binding', default='terminal.local.json')
    parser.add_argument('--webhook-token', default='webhook.local.token')
    args = parser.parse_args()
    target = None
    attempted = False
    binding = None
    try:
        spec = TerminalSpec.load(args.terminal_binding)
        # Load the secret before touching MT5 so a missing token never opens a session.
        token = load_token(args.webhook_token)
        if sys.platform != 'win32':
            raise BindingError('Windows専用。接続しません。')
        target = find_running_terminal(expected_path=spec.exe)
        if not target.alive(): raise BindingError('対象端末が終了しています。')
        binding = TerminalBinding(spec, target)
        attempted = True
        if not mt5.initialize(spec.exe, timeout=10000):
            raise BindingError('対象端末への接続失敗。')
        binding.check(mt5, trading=True)
        state = GridState()
        server = TradingServer(state, token)
        manager = GridManager(state, binding=binding)
        # Worker exceptions latch the shared guard. The monitoring loop sees the
        # latch even when there is no zone, so another worker cannot keep trading.
        def executor():
            try:
                manager.run_executor()
            except Exception as exc:
                binding.stop()
                logger.error('執行停止 (%s: %s)。端末・口座と未確定注文の確認が必要です。', type(exc).__name__, exc)
        threading.Thread(target=server.run, daemon=True).start()
        worker = threading.Thread(target=executor, daemon=True)
        worker.start()
        try:
            manager.run_monitor()
        finally:
            binding.stop()
            worker.join()
    except (Exception, KeyboardInterrupt) as exc:
        if binding is not None: binding.stop()
        logger.error('起動・売買処理停止 (%s: %s)。ローカル設定、専用端末、未確定注文を確認してください。', type(exc).__name__, exc)
        return 1
    finally:
        if attempted: mt5.shutdown()
        if target is not None: target.close()
    return 0


if __name__ == '__main__':
    setup_logging()
    raise SystemExit(main())
