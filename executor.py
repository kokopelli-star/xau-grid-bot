import MetaTrader5 as mt5
import numpy as np
import time
from functools import wraps
from terminal_binding import BindingError
from bot_logging import get_logger

logger = get_logger("executor")

# 一時的な価格変動等で再試行可能なMT5リターンコード (REQUOTE, PRICE_CHANGED, PRICE_OFF)
RETRYABLE_RETCODES = frozenset({10004, 10020, 10021})
DEAL_MAX_RETRIES = 3


def guarded(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        try:
            self.check_terminal()
            return method(self, *args, **kwargs)
        except Exception as exc:
            logger.error("処理 %s で異常停止ガードが作動しました (%s: %s)", method.__name__, type(exc).__name__, exc)
            if self.binding is not None: self.binding.stop()
            if not getattr(self, "_stop_notified", False):
                self._stop_notified = True
                self.send_discord_message(
                    f"🚨 **[{self.symbol}] ボット異常停止（ガード作動）**\n"
                    f"処理 `{method.__name__}` 中にエラーまたは端末/注文異常を検知し、追加発注を停止しました。\n"
                    f"MT5の端末・口座・未確定注文・ポジションを手動で確認してください。"
                )
            raise BindingError("売買処理停止。端末・口座と未確定注文を本人が確認してください。") from None
    return call

# --- 執行・監視クラス ---
class GridManager:
    def __init__(self, state, symbol="XAUUSD", volume=0.02, half_close_dist=10.0, binding=None):
        self.binding = binding
        self.state = state
        self.symbol = symbol
        self.volume = volume
        self.atr_period = 14  # ATRの計算期間
        self.atr_multiplier = 0.5 # バッファ倍率（まずは0.5で設定）
        self.half_close_dist = half_close_dist
        self.half_close_done = False
        self.zone_entered = False
        self.last_m1_time = None
        self._stop_notified = False
        self._disconnected_logged = False

    def _is_temporarily_disconnected(self):
        if self.binding is None:
            return False
        checker = getattr(self.binding, "is_temporarily_disconnected", None)
        if not callable(checker):
            return False
        return checker(mt5) is True

    def check_terminal(self):
        if self.binding is None:
            raise BindingError('専用端末設定がありません。発注しません。')
        self.binding.check(mt5, trading=True)

    def send(self, request, *, allow_nonfatal_reject=False):
        if self.binding is None:
            raise BindingError('専用端末設定がありません。発注しません。')
        # Keep result classification and the stop latch atomic across both workers.
        with self.binding.lock:
            self.check_terminal()
            result = self.binding.send(mt5, request)
            retcode = getattr(result, 'retcode', None)
            comment = getattr(result, 'comment', '')
            action = request.get('action')
            if result is None:
                logger.error("order_send 結果が None（送信成否不明）のため停止: action=%s", action)
                self.binding.stop()
                raise BindingError('注文結果未確認または拒否。追加送信を停止し本人照合が必要です。')
            if retcode in (10008, 10009, 10010):
                return result
            if allow_nonfatal_reject:
                logger.warning(
                    "注文がブローカーにより拒否されました（処理継続）: action=%s, retcode=%s, comment=%s",
                    action, retcode, comment,
                )
                return result
            logger.error(
                "注文結果未確認または拒否のため停止: action=%s, retcode=%s, comment=%s",
                action, retcode, comment,
            )
            self.binding.stop()
            raise BindingError('注文結果未確認または拒否。追加送信を停止し本人照合が必要です。')

    def get_filling_mode(self):
        info = mt5.symbol_info(self.symbol)
        if info is None:
            return mt5.ORDER_FILLING_IOC # フォールバック
        
        filling_mode = info.filling_mode
        # Python の MetaTrader5 モジュールには SYMBOL_FILLING_* 定数が定義されていないため、直接整数値で判定
        # 1: SYMBOL_FILLING_FOK
        # 2: SYMBOL_FILLING_IOC
        if filling_mode & 1:
            return mt5.ORDER_FILLING_FOK
        elif filling_mode & 2:
            return mt5.ORDER_FILLING_IOC
        else:
            return mt5.ORDER_FILLING_RETURN

    def get_atr(self):
        # 15分足のデータを取得 (期間+1本分)
        rates = mt5.copy_rates_from_pos(self.symbol, mt5.TIMEFRAME_M15, 0, self.atr_period + 1)
        if rates is None or len(rates) < self.atr_period + 1:
            return 0.0

        high = rates['high']
        low = rates['low']
        close = rates['close']

        # True Range の計算
        tr = np.maximum(high[1:] - low[1:],
                        np.maximum(abs(high[1:] - close[:-1]), abs(low[1:] - close[:-1])))

        # ATR (単純移動平均)
        return np.mean(tr)

    def send_discord_message(self, text):
        import os
        import urllib.request
        import json

        webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")
        if not webhook_url:
            logger.warning("DISCORD_WEBHOOK_URL が設定されていないため、Discord通知をスキップします。")
            return

        payload = {"content": text}
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0"
        }
        req = urllib.request.Request(
            webhook_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                pass
        except Exception as e:
            logger.error(f"Discord通知の送信に失敗しました: {e}")

    @guarded
    def place_grid_orders(self, min_p=None, max_p=None, direction=None):
        # ゾーン内に5つの指値を配置 (現在価格との位置関係に応じてLIMIT/STOPを動的に切り替え)
        if min_p is None or max_p is None or direction is None:
            s_min, s_max, s_dir, _, _ = self.state.snapshot()
            min_p = s_min if min_p is None else min_p
            max_p = s_max if max_p is None else max_p
            direction = s_dir if direction is None else direction
        steps = [min_p + (max_p - min_p) * i / 4 for i in range(5)]

        tick = mt5.symbol_info_tick(self.symbol)
        if tick is None:
            err_msg = "❌ [Error] ティック情報の取得に失敗したため、グリッド注文を配置できませんでした"
            logger.error(err_msg)
            self.send_discord_message(f"🔔 **{self.symbol} グリッド注文結果**\n{err_msg}")
            return

        is_buy = (direction == "buy")
        direction_str = "買い (BUY)" if is_buy else "売り (SELL)"

        success_count = 0
        details = []
        for price in steps:
            price_r = round(price, 2)
            if is_buy:
                if price_r < tick.ask:
                    order_type = mt5.ORDER_TYPE_BUY_LIMIT
                    order_type_str = "BUY LIMIT"
                else:
                    order_type = mt5.ORDER_TYPE_BUY_STOP
                    order_type_str = "BUY STOP"
            else:
                if price_r > tick.bid:
                    order_type = mt5.ORDER_TYPE_SELL_LIMIT
                    order_type_str = "SELL LIMIT"
                else:
                    order_type = mt5.ORDER_TYPE_SELL_STOP
                    order_type_str = "SELL STOP"

            request = {
                "action": mt5.TRADE_ACTION_PENDING,
                "symbol": self.symbol,
                "volume": self.volume,
                "type": order_type,
                "price": price_r,
                "magic": 123456,
                "type_filling": self.get_filling_mode(),
            }
            result = self.send(request)
            if result is None:
                err_msg = f"注文送信失敗 (結果が返されませんでした): 価格 {price_r} ({order_type_str})"
                logger.error(err_msg)
                details.append(f"❌ 価格 {price_r} ({order_type_str}): 失敗 (No Response)")
            elif result.retcode != mt5.TRADE_RETCODE_DONE:
                err_msg = f"注文送信失敗: 価格 {price_r} ({order_type_str}), retcode={result.retcode}"
                logger.error(err_msg)
                details.append(f"❌ 価格 {price_r} ({order_type_str}): 失敗 (retcode={result.retcode})")
            else:
                success_count += 1
                details.append(f"✅ 価格 {price_r} ({order_type_str}): 成功 (ticket={getattr(result, 'order', 'N/A')})")

        if success_count == len(steps):
            summary = f"グリッド注文配置完了 ({direction_str}): {min_p} - {max_p}"
        else:
            summary = f"グリッド注文配置完了（一部または全て失敗）: 成功 {success_count}/{len(steps)} ({direction_str}): {min_p} - {max_p}"

        logger.info(summary)

        # Discord通知メッセージ構築
        discord_text = (
            f"🔔 **{self.symbol} グリッド注文結果**\n"
            f"・方向: {direction_str}\n"
            f"・ゾーン: {min_p} - {max_p}\n"
            f"・現在価格: Ask={tick.ask:.2f}, Bid={tick.bid:.2f}\n"
            f"・結果: {summary}\n"
            f"・詳細:\n" + "\n".join(details)
        )
        self.send_discord_message(discord_text)


    def _cancel_pending_orders(self):
        orders = mt5.orders_get(symbol=self.symbol)
        if not orders:
            return False
        for order in orders:
            result = self.send(
                {"action": mt5.TRADE_ACTION_REMOVE, "order": order.ticket},
                allow_nonfatal_reject=True,
            )
            if result.retcode in (10008, 10009, 10010):
                continue
            # 指値取消の瞬間に約定または消滅した場合、未約定一覧に残っていなければ競合完了として扱う
            time.sleep(0.1)
            remaining = mt5.orders_get(symbol=self.symbol)
            if remaining is None or any(o.ticket == order.ticket for o in remaining):
                logger.error(
                    "未約定注文のキャンセルに失敗し注文が残存しています: ticket=%s, retcode=%s, comment=%s",
                    order.ticket,
                    result.retcode,
                    getattr(result, "comment", ""),
                )
                self.binding.stop()
                raise BindingError("注文結果未確認または拒否。追加送信を停止し本人照合が必要です。")
            logger.info(
                "未約定注文 %s はキャンセル送信時に既に約定または消滅していました (retcode=%s)",
                order.ticket,
                result.retcode,
            )
        return True

    @guarded
    def close_all_positions(self):
        # 保有ポジションと指値を全決済・全キャンセル
        self._cancel_pending_orders()

        positions = mt5.positions_get(symbol=self.symbol)
        if positions:
            for pos in positions:
                for attempt in range(1, DEAL_MAX_RETRIES + 1):
                    tick = mt5.symbol_info_tick(self.symbol)
                    if tick is None:
                        logger.warning(f"ティック情報の取得に失敗したため、ポジション {pos.ticket} をクローズできません")
                        break
                    close_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
                    price = tick.bid if close_type == mt5.ORDER_TYPE_SELL else tick.ask
                    request = {
                        "action": mt5.TRADE_ACTION_DEAL,
                        "symbol": self.symbol,
                        "volume": pos.volume,
                        "type": close_type,
                        "position": pos.ticket,
                        "price": price,
                        "deviation": 20,
                        "magic": 123456,
                        "comment": "grid close all",
                        "type_time": mt5.ORDER_TIME_GTC,
                        "type_filling": self.get_filling_mode(),
                    }
                    result = self.send(request, allow_nonfatal_reject=True)
                    if result.retcode == mt5.TRADE_RETCODE_DONE:
                        break
                    if result.retcode in RETRYABLE_RETCODES and attempt < DEAL_MAX_RETRIES:
                        logger.warning(f"ポジションクローズ再試行 ({attempt}/{DEAL_MAX_RETRIES}): ticket={pos.ticket}, retcode={result.retcode}")
                        time.sleep(0.3)
                        continue
                    logger.error(f"ポジションクローズ失敗: ticket={pos.ticket}, retcode={result.retcode}")
                    break

        # 決済完了を同期的に待機する（最大5秒）
        logger.info("ポジションの完全決済を待機中...")
        start_time = time.time()
        while time.time() - start_time < 5.0:
            remaining_positions = mt5.positions_get(symbol=self.symbol)
            if not remaining_positions:
                logger.info("すべてのポジションの決済完了を確認しました。")
                break
            time.sleep(0.1)
        else:
            # タイムアウト時に対象ポジションが残っていた場合
            remaining_positions = mt5.positions_get(symbol=self.symbol)
            if remaining_positions:
                tickets = [str(pos.ticket) for pos in remaining_positions]
                err_msg = (
                    f"⚠️ **[{self.symbol}] ポジションクローズタイムアウト**\n"
                    f"一部のポジションが正常にクローズされませんでした。手動で確認してください。\n"
                    f"・残存チケット: {', '.join(tickets)}"
                )
                logger.error(err_msg)
                self.send_discord_message(err_msg)

        logger.info("全ポジション・注文のクリア処理が完了しました")

    @guarded
    def handle_breakout_exit(self, is_buy):
        # 1. 未約定の注文（指値）を全てキャンセル
        if self._cancel_pending_orders():
            logger.info("未約定の指値注文をすべてキャンセルしました")

        # 2. ポジション取得
        positions = mt5.positions_get(symbol=self.symbol)
        if not positions:
            logger.info("ポジションがありません。指値のキャンセルのみ完了しました。")
            return

        # 3. 最も建値の良いポジションを特定（買いは最低価格、売りは最高価格）
        if is_buy:
            best_pos = min(positions, key=lambda p: p.price_open)
        else:
            best_pos = max(positions, key=lambda p: p.price_open)
        direction_str = "買い" if is_buy else "売り"
        logger.info(f"最良建値ポジションを特定 ({direction_str}): ticket={best_pos.ticket}, price_open={best_pos.price_open}")

        # 4. 最良ポジション以外（建値の悪いもの）を全決済
        closed_tickets = []
        for pos in positions:
            if pos.ticket == best_pos.ticket:
                continue

            for attempt in range(1, DEAL_MAX_RETRIES + 1):
                tick = mt5.symbol_info_tick(self.symbol)
                if tick is None:
                    logger.warning(f"ティック情報の取得に失敗したため、ポジション {pos.ticket} をクローズできません")
                    break
                close_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
                price = tick.bid if close_type == mt5.ORDER_TYPE_SELL else tick.ask
                request = {
                    "action": mt5.TRADE_ACTION_DEAL,
                    "symbol": self.symbol,
                    "volume": pos.volume,
                    "type": close_type,
                    "position": pos.ticket,
                    "price": price,
                    "deviation": 20,
                    "magic": 123456,
                    "comment": "grid profit exit",
                    "type_time": mt5.ORDER_TIME_GTC,
                    "type_filling": self.get_filling_mode(),
                }
                result = self.send(request, allow_nonfatal_reject=True)
                if result.retcode == mt5.TRADE_RETCODE_DONE:
                    closed_tickets.append(str(pos.ticket))
                    logger.info(f"建値の悪いポジションをクローズしました: ticket={pos.ticket}, price_open={pos.price_open}")
                    break
                if result.retcode in RETRYABLE_RETCODES and attempt < DEAL_MAX_RETRIES:
                    logger.warning(f"ブレイクアウト決済を再試行 ({attempt}/{DEAL_MAX_RETRIES}): ticket={pos.ticket}, retcode={result.retcode}")
                    time.sleep(0.3)
                    continue
                logger.error(f"ポジションクローズ失敗: ticket={pos.ticket}, retcode={result.retcode}")
                break

        # 5. 残した最良ポジションのストップロス（SL）を建値に変更してリスクフリーにする
        # 他ポジションの決済処理がMT5サーバー側で反映されるのを少し待つ
        time.sleep(0.5)
        updated_positions = mt5.positions_get(symbol=self.symbol)
        if not updated_positions:
            logger.info("最良ポジションが見つかりません（既に決済された可能性があります）")
            return

        best_pos_updated = next((p for p in updated_positions if p.ticket == best_pos.ticket), None)
        if best_pos_updated is None:
            logger.warning(f"最良ポジション (ticket={best_pos.ticket}) の再取得に失敗しました")
            return

        tick = mt5.symbol_info_tick(self.symbol)
        sym_info = mt5.symbol_info(self.symbol)
        if tick is None or sym_info is None:
            logger.warning("シンボル情報またはティック情報の取得に失敗したため、SL変更をスキップします")
            return

        stops_level = sym_info.trade_stops_level * sym_info.point
        target_sl = round(best_pos_updated.price_open, 2)

        is_sl_valid = False
        if is_buy:
            # 買い: SL <= Bid - StopsLevel
            max_allowed_sl = tick.bid - stops_level
            if target_sl <= max_allowed_sl:
                is_sl_valid = True
            else:
                logger.warning(f"ストップレベル違反のため建値SLを設定できません。建値: {target_sl:.2f}, 設定可能最大値: {max_allowed_sl:.2f} (Bid: {tick.bid:.2f}, StopsLevel: {stops_level:.4f})")
        else:
            # 売り: SL >= Ask + StopsLevel
            min_allowed_sl = tick.ask + stops_level
            if target_sl >= min_allowed_sl:
                is_sl_valid = True
            else:
                logger.warning(f"ストップレベル違反のため建値SLを設定できません。建値: {target_sl:.2f}, 設定可能最小値: {min_allowed_sl:.2f} (Ask: {tick.ask:.2f}, StopsLevel: {stops_level:.4f})")

        sl_status = "スキップ（ストップレベル違反）"
        if is_sl_valid:
            sl_request = {
                "action": mt5.TRADE_ACTION_SLTP,
                "position": best_pos_updated.ticket,
                "symbol": self.symbol,
                "sl": target_sl,
                "tp": best_pos_updated.tp  # 既存のTPを維持
            }
            result = self.send(sl_request, allow_nonfatal_reject=True)
            if result.retcode == mt5.TRADE_RETCODE_DONE:
                sl_status = f"建値 {target_sl:.2f} に設定完了"
                logger.info(f"最良ポジション {best_pos_updated.ticket} の逆指値(SL)を建値 {target_sl:.2f} に設定しました (リスクフリー化完了)")
            else:
                sl_status = f"設定失敗 (retcode={result.retcode})"
                logger.error(f"最良ポジションの逆指値設定に失敗しました: ticket={best_pos_updated.ticket}, retcode={result.retcode}")
        else:
            logger.warning("リスクフリーSLの設定をスキップします。")

        self.send_discord_message(
            f"✅ **[{self.symbol}] ブレイクアウト利確 ({direction_str})**\n"
            f"・決済ポジション: {', '.join(closed_tickets) if closed_tickets else 'なし'}\n"
            f"・残存最良ポジション: ticket={best_pos_updated.ticket} (建値 {best_pos_updated.price_open:.2f})\n"
            f"・建値SL: {sl_status}"
        )

    @guarded
    def check_and_execute_half_close(self, current_price, ask_price=None):
        if self.half_close_done:
            return

        positions = mt5.positions_get(symbol=self.symbol)
        if not positions:
            return

        bid_price = current_price
        close_buy_price = ask_price if ask_price is not None else current_price
        is_buy = (self.state.direction == "buy")

        if is_buy:
            best_pos = min(positions, key=lambda p: p.price_open)
            profit_pips = bid_price - best_pos.price_open
        else:
            best_pos = max(positions, key=lambda p: p.price_open)
            profit_pips = best_pos.price_open - close_buy_price

        if profit_pips >= self.half_close_dist:
            logger.info(f"部分利確トリガー検知 (利益幅: {profit_pips:.2f} >= 設定幅: {self.half_close_dist})")
            closed_details = []

            for pos in positions:
                half_vol = round(pos.volume / 2, 2)
                if half_vol < 0.01:
                    continue

                close_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
                exec_price = bid_price if close_type == mt5.ORDER_TYPE_SELL else close_buy_price

                for attempt in range(1, DEAL_MAX_RETRIES + 1):
                    if attempt > 1:
                        latest_tick = mt5.symbol_info_tick(self.symbol)
                        if latest_tick is not None:
                            exec_price = latest_tick.bid if close_type == mt5.ORDER_TYPE_SELL else latest_tick.ask
                    request = {
                        "action": mt5.TRADE_ACTION_DEAL,
                        "symbol": self.symbol,
                        "volume": half_vol,
                        "type": close_type,
                        "position": pos.ticket,
                        "price": exec_price,
                        "deviation": 20,
                        "magic": 123456,
                        "comment": "grid half close",
                        "type_time": mt5.ORDER_TIME_GTC,
                        "type_filling": self.get_filling_mode(),
                    }
                    result = self.send(request, allow_nonfatal_reject=True)
                    if result.retcode == mt5.TRADE_RETCODE_DONE:
                        logger.info(f"ポジション {pos.ticket} を半分決済しました (ロット: {pos.volume} -> {half_vol})")
                        closed_details.append(f"ticket={pos.ticket} ({pos.volume}→{half_vol})")
                        break
                    if result.retcode in RETRYABLE_RETCODES and attempt < DEAL_MAX_RETRIES:
                        logger.warning(f"半分決済を再試行 ({attempt}/{DEAL_MAX_RETRIES}): ticket={pos.ticket}, retcode={result.retcode}")
                        time.sleep(0.3)
                        continue
                    logger.error(f"半分決済失敗: ticket={pos.ticket}, retcode={result.retcode}")
                    break

            self.half_close_done = True
            if closed_details:
                self.send_discord_message(
                    f"💰 **[{self.symbol}] 部分利確（ハーフクローズ）**\n"
                    f"・利益幅: {profit_pips:.2f} (>= {self.half_close_dist})\n"
                    f"・対象: {', '.join(closed_details)}"
                )

    @guarded
    def run_executor(self):
        while True:
            if self._is_temporarily_disconnected():
                if not self._disconnected_logged:
                    self._disconnected_logged = True
                    logger.warning("MT5サーバーとの接続が一時切断されています。復旧を待機します...")
                time.sleep(5)
                continue
            if self._disconnected_logged:
                self._disconnected_logged = False
                logger.info("MT5サーバーとの接続復旧を確認しました。処理を再開します。")
            self.check_terminal()
            req = self.state.claim_new_request()
            if req is not None:
                min_p, max_p, direction, version = req
                self.close_all_positions()
                self.place_grid_orders(min_p=min_p, max_p=max_p, direction=direction)
                self.half_close_done = False
                self.zone_entered = False
                self.last_m1_time = None
                self.state.complete_request(version)
            time.sleep(1)

    @guarded
    def run_monitor(self):
        logger.info("監視ループ開始...")
        while True:
            if self._is_temporarily_disconnected():
                if not self._disconnected_logged:
                    self._disconnected_logged = True
                    logger.warning("MT5サーバーとの接続が一時切断されています。復旧を待機します...")
                time.sleep(5)
                continue
            if self._disconnected_logged:
                self._disconnected_logged = False
                logger.info("MT5サーバーとの接続復旧を確認しました。監視を再開します。")
            self.check_terminal()
            min_p, max_p, direction, is_new_request, version = self.state.snapshot()
            if not is_new_request:
                tick = mt5.symbol_info_tick(self.symbol)

                if tick:
                    # ブレイクアウト利確でゾーン監視終了(min_p == 0)した後も、
                    # 残存ポジションに対する半分利確は継続して監視する
                    if version > 0 and not self.half_close_done:
                        self.check_and_execute_half_close(tick.bid, tick.ask)

                    # ゾーンが設定されている場合のみ進入・損切り・ブレイクアウト利確を監視
                    if min_p > 0:
                        current_price = tick.bid
                        atr = self.get_atr()
                        buffer = atr * self.atr_multiplier
                        is_buy = (direction == "buy")

                        # 1分足(M1)の確定判定
                        m1_confirmed = False
                        m1_close_price = current_price
                        rates = mt5.copy_rates_from_pos(self.symbol, mt5.TIMEFRAME_M1, 0, 2)
                        if rates is not None and len(rates) >= 2:
                            latest_m1_time = rates[1]['time']
                            if self.last_m1_time is None:
                                # 初回取得時はタイムスタンプを保存するのみ
                                self.last_m1_time = latest_m1_time
                            elif latest_m1_time != self.last_m1_time:
                                # タイムスタンプが切り替わったら確定とみなす
                                m1_confirmed = True
                                m1_close_price = rates[0]['close'] # 直前に確定した1分足の終値
                                self.last_m1_time = latest_m1_time

                        # ゾーンへの進入判定（価格がゾーン内に入った、または既にポジションが約定している）
                        if not self.zone_entered:
                            if min_p <= current_price <= max_p:
                                self.zone_entered = True
                                logger.info(f"価格がゾーン内に進入しました (Price: {current_price:.2f}, Range: {min_p:.2f} - {max_p:.2f})")
                            elif mt5.positions_get(symbol=self.symbol):
                                self.zone_entered = True
                                logger.info(f"ポジション約定を検知したためゾーン進入とみなします (Price: {current_price:.2f}, Range: {min_p:.2f} - {max_p:.2f})")

                        # 1. 損切り判定 (一度ゾーンに進入した、かつ監視中の場合のみ、リアルタイム現在価格で実行)
                        if self.zone_entered:
                            if is_buy:
                                # 買いグリッドの損切り (下限割れ、バッファあり)
                                sl_line = min_p - buffer
                                if current_price < sl_line:
                                    logger.warning(f"ゾーン下限逸脱（買い損切り）検知! (Price: {current_price}, SLライン: {sl_line:.2f}, ATR: {atr:.2f})")
                                    self.close_all_positions()
                                    self.send_discord_message(
                                        f"🛑 **[{self.symbol}] 損切り実行（買い）**\n"
                                        f"・現在価格: {current_price:.2f} < SLライン: {sl_line:.2f}\n"
                                        f"・ゾーン: {min_p:.2f} - {max_p:.2f} (ATR: {atr:.2f})"
                                    )
                                    self.state.clear_zone(version) # 監視終了
                                    continue
                            else:
                                # 売りグリッドの損切り (上限突破、バッファあり)
                                sl_line = max_p + buffer
                                if current_price > sl_line:
                                    logger.warning(f"ゾーン上限逸脱（売り損切り）検知! (Price: {current_price}, SLライン: {sl_line:.2f}, ATR: {atr:.2f})")
                                    self.close_all_positions()
                                    self.send_discord_message(
                                        f"🛑 **[{self.symbol}] 損切り実行（売り）**\n"
                                        f"・現在価格: {current_price:.2f} > SLライン: {sl_line:.2f}\n"
                                        f"・ゾーン: {min_p:.2f} - {max_p:.2f} (ATR: {atr:.2f})"
                                    )
                                    self.state.clear_zone(version) # 監視終了
                                    continue

                        # 2. 利確判定 (一度ゾーンに進入した、かつ監視中の場合のみ、1分足確定時の終値で実行)
                        if self.zone_entered and m1_confirmed:
                            if is_buy:
                                # 買いグリッドの利確 (1分足終値が上限突破、バッファなし)
                                if m1_close_price > max_p:
                                    logger.info(f"1分足確定による利確検知（買い）! (M1終値: {m1_close_price:.2f}, TPライン: {max_p:.2f})")
                                    self.handle_breakout_exit(is_buy=True)
                                    self.state.clear_zone(version) # 監視終了
                            else:
                                # 売りグリッドの利確 (1分足終値が下限割れ、バッファなし)
                                if m1_close_price < min_p:
                                    logger.info(f"1分足確定による利確検知（売り）! (M1終値: {m1_close_price:.2f}, TPライン: {min_p:.2f})")
                                    self.handle_breakout_exit(is_buy=False)
                                    self.state.clear_zone(version) # 監視終了

            time.sleep(1)

