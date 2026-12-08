"""Inert fixed-terminal identity checks. No credentials, login or auto discovery."""
import hashlib
import json
import ntpath
import threading
try:
    from bot_logging import get_logger
    _logger = get_logger("terminal_binding")
except Exception:
    _logger = None


class BindingError(RuntimeError):
    pass


class RequestNotSent(BindingError):
    """A final preflight rejected the request before native invocation."""


def canonical_path(value):
    if not isinstance(value, str) or not value or '\x00' in value:
        raise BindingError('terminal binding path required')
    drive, tail = ntpath.splitdrive(value)
    if len(drive) != 2 or drive[1] != ':' or not tail.startswith(('\\', '/')):
        raise BindingError('absolute local Windows path required')
    return ntpath.normcase(ntpath.normpath(value))


class TerminalSpec:
    KEYS = {'terminal_exe_path', 'terminal_data_path', 'expected_account_login', 'expected_account_server'}

    def __init__(self, values):
        if not isinstance(values, dict) or set(values) != self.KEYS:
            raise BindingError('exact terminal binding fields required')
        self.exe = canonical_path(values['terminal_exe_path'])
        self.data = canonical_path(values['terminal_data_path'])
        if ntpath.basename(self.exe) not in ('terminal64.exe', 'metatrader64.exe'):
            raise BindingError('supported MT5 executable required')
        self.installation = ntpath.dirname(self.exe)
        self.login = values['expected_account_login']
        self.server = values['expected_account_server']
        if type(self.login) is not int or self.login <= 0 or not isinstance(self.server, str) or not self.server.strip():
            raise BindingError('expected account identity required')
        self.fingerprint = hashlib.sha256(json.dumps([self.exe, self.data, self.login, self.server],
                                                     separators=(',', ':')).encode()).hexdigest()

    @classmethod
    def from_config(cls, config):
        return cls({key:getattr(config, key) for key in cls.KEYS})

    @classmethod
    def load(cls, path):
        try:
            def unique(pairs):
                result = {}
                for key, value in pairs:
                    if key in result: raise BindingError('duplicate binding field')
                    result[key] = value
                return result
            with open(path, encoding='utf-8-sig') as stream:
                return cls(json.load(stream, object_pairs_hook=unique))
        except Exception:
            raise BindingError('terminal binding file invalid; details withheld') from None


class TerminalBinding:
    def __init__(self, spec, target):
        self.spec, self.target = spec, target
        self.failed = False
        self.lock = threading.RLock()

    def stop(self):
        with self.lock:
            self.failed = True

    def is_temporarily_disconnected(self, api):
        """Return True only when the exact bound terminal/account is alive but temporarily disconnected."""
        with self.lock:
            if self.failed:
                return False
            try:
                if not self.target.alive() or canonical_path(self.target.path) != self.spec.exe:
                    return False
                terminal = api.terminal_info()
                if terminal is None or terminal.connected is not False:
                    return False
                if (canonical_path(terminal.path) != self.spec.installation
                        or canonical_path(terminal.data_path) != self.spec.data):
                    return False
                account = api.account_info()
                if account is not None:
                    if (type(account.login) is not int or account.login != self.spec.login
                            or account.server != self.spec.server):
                        return False
                return True
            except Exception:
                return False

    def check(self, api, trading=False):
        with self.lock:
            reason = 'guard check error'
            try:
                if self.failed or not self.target.alive() or canonical_path(self.target.path) != self.spec.exe:
                    reason = 'terminal process changed or already latched'
                    raise BindingError(reason)
                # Two observations reduce (but cannot eliminate) manual account-switch races.
                for _ in range(2):
                    terminal, account = api.terminal_info(), api.account_info()
                    if (terminal is None or account is None or terminal.connected is not True
                        or canonical_path(terminal.path) != self.spec.installation
                        or canonical_path(terminal.data_path) != self.spec.data
                        or type(account.login) is not int or account.login != self.spec.login
                        or account.server != self.spec.server):
                        if terminal is None or account is None:
                            reason = 'terminal_info or account_info unavailable'
                        elif terminal.connected is not True:
                            reason = 'terminal disconnected'
                        else:
                            reason = 'terminal or account mismatch'
                        raise BindingError(reason)
                    if trading and (terminal.trade_allowed is not True
                        or getattr(terminal, 'tradeapi_disabled', True) is not False
                        or account.trade_allowed is not True or account.trade_expert is not True):
                        reason = 'trading permission unavailable'
                        raise BindingError(reason)
                if not self.target.alive():
                    reason = 'terminal exited'
                    raise BindingError(reason)
            except Exception as exc:
                self.failed = True
                if _logger is not None:
                    _logger.error("TerminalBinding.check 失敗 (%s: %s)", type(exc).__name__, reason)
                raise BindingError('terminal/account guard stopped; local review and restart required') from None

    def send(self, api, request, before_send=None):
        with self.lock:
            self.check(api, trading=True)
            if before_send is not None:
                before_send()
            try:
                result = api.order_send(request)
                self.check(api, trading=True)
                return result
            except Exception as exc:
                self.failed = True
                if _logger is not None:
                    _logger.error("TerminalBinding.send 失敗 (%s)", type(exc).__name__)
                # This exception follows a potentially executed request. Never retry it blindly.
                raise BindingError('sent request outcome unknown; guard stopped; reconcile before restart') from None
