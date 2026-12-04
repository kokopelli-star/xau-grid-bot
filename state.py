import threading

# --- 状態管理クラス ---
class GridState:
    def __init__(self):
        self.min_price = 0.0
        self.max_price = 0.0
        self.direction = "buy"  # "buy" or "sell"
        self.is_new_request = False
        self.version = 0
        self.lock = threading.Lock()

    def update_zone(self, min_p, max_p, direction="buy"):
        with self.lock:
            self.min_price = min_p
            self.max_price = max_p
            self.direction = direction
            self.is_new_request = True
            self.version += 1

    def claim_new_request(self):
        with self.lock:
            if not self.is_new_request:
                return None
            return (self.min_price, self.max_price, self.direction, self.version)

    def complete_request(self, handled_version):
        with self.lock:
            if self.version == handled_version:
                self.is_new_request = False

    def snapshot(self):
        with self.lock:
            return (self.min_price, self.max_price, self.direction, self.is_new_request, self.version)

    def clear_zone(self, expected_version=None):
        with self.lock:
            if expected_version is None or self.version == expected_version:
                self.min_price = 0.0

