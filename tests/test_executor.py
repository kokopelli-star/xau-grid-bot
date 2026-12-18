import unittest
from unittest.mock import patch, MagicMock
import numpy as np
from state import GridState
from executor import GridManager
from terminal_binding import BindingError

class TestGridManager(unittest.TestCase):
    def setUp(self):
        # テスト用の状態管理オブジェクトを作成
        self.state = GridState()
        # 買いグリッドのゾーンを設定 (2340.0 〜 2360.0)
        self.state.update_zone(2340.0, 2360.0, "buy")
        self.state.is_new_request = False
        
        # GridManagerを初期化
        # Strategy-only tests inject a mock guard; real guard coverage is separate.
        binding = MagicMock()
        binding.send.side_effect = lambda api, request: api.order_send(request)
        self.manager = GridManager(self.state, binding=binding, symbol="XAUUSD", volume=0.02, half_close_dist=10.0)

    def _get_mock_rates(self, count, high_val, low_val, close_val):
        """ATR計算用のモックデータを生成するヘルパー関数"""
        dtype = [
            ('time', 'i8'),
            ('open', 'f8'),
            ('high', 'f8'),
            ('low', 'f8'),
            ('close', 'f8'),
            ('tick_volume', 'i8'),
            ('spread', 'i8'),
            ('real_volume', 'i8')
        ]
        rates = np.zeros(count, dtype=dtype)
        rates['high'] = high_val
        rates['low'] = low_val
        rates['close'] = close_val
        return rates

    @patch('executor.mt5')
    def test_check_and_execute_half_close_not_triggered(self, mock_mt5):
        """利益幅が設定幅（10.0）に達していない場合は部分利確を実行しない"""
        # 建値 2340.0 のポジションが存在する状態をモック化
        mock_position = MagicMock()
        mock_position.ticket = 5001
        mock_position.volume = 0.02
        mock_position.price_open = 2340.0
        mock_position.type = 0 # POSITION_TYPE_BUY
        
        mock_mt5.positions_get.return_value = [mock_position]
        
        # 現在価格 2349.0 (利益 9.0 < 10.0)
        self.manager.check_and_execute_half_close(2349.0)
        
        # 決済注文が送信されていないこと
        mock_mt5.order_send.assert_not_called()
        self.assertFalse(self.manager.half_close_done)

    @patch('executor.mt5')
    def test_check_and_execute_half_close_triggered(self, mock_mt5):
        """利益幅が設定幅（10.0）に達した場合に部分利確を実行し、フラグを更新する"""
        mock_position = MagicMock()
        mock_position.ticket = 5001
        mock_position.volume = 0.02
        mock_position.price_open = 2340.0
        mock_position.type = 0 # POSITION_TYPE_BUY
        
        mock_mt5.positions_get.return_value = [mock_position]
        mock_mt5.TRADE_RETCODE_DONE = 10009
        mock_mt5.TRADE_ACTION_DEAL = 1
        mock_mt5.order_send.return_value.retcode = 10009

        # 現在価格 2350.0 (利益 10.0 >= 10.0)
        self.manager.check_and_execute_half_close(2350.0)
        
        # 決済注文が1度送信されたこと
        mock_mt5.order_send.assert_called_once()
        self.assertTrue(self.manager.half_close_done)
        
        # 元ロットの半分(0.01)でクローズされていることを検証
        sent_request = mock_mt5.order_send.call_args[0][0]
        self.assertEqual(sent_request["action"], 1) # TRADE_ACTION_DEAL
        self.assertEqual(sent_request["volume"], 0.01)
        self.assertEqual(sent_request["position"], 5001)

    @patch('executor.time.sleep', side_effect=InterruptedError("Loop exit"))
    @patch('executor.mt5')
    def test_run_monitor_breakout_exit_buy_profit(self, mock_mt5, mock_sleep):
        """買いグリッドにてゾーン上限（max_price + buffer）を突破した際、利確処理（最良ポジ以外を決済＆SL建値化）を行うこと"""
        # 最良ポジションとそれ以外のポジションを用意
        pos_best = MagicMock()
        pos_best.ticket = 5001
        pos_best.volume = 0.02
        pos_best.price_open = 2340.0
        pos_best.type = 0 # POSITION_TYPE_BUY

        pos_worst = MagicMock()
        pos_worst.ticket = 5002
        pos_worst.volume = 0.02
        pos_worst.price_open = 2350.0
        pos_worst.type = 0 # POSITION_TYPE_BUY

        mock_mt5.positions_get.return_value = [pos_best, pos_worst]
        mock_mt5.orders_get.return_value = []
        mock_mt5.TRADE_RETCODE_DONE = 10009
        mock_mt5.order_send.return_value.retcode = 10009
        mock_mt5.TRADE_ACTION_DEAL = 1
        mock_mt5.TRADE_ACTION_SLTP = 6

        # ATR = 10.0 のダミーデータ (buffer = ATR * 0.5 = 5.0)
        # 上限 2360.0 + 5.0 = 2365.0
        mock_mt5.copy_rates_from_pos.return_value = self._get_mock_rates(15, 2355.0, 2345.0, 2350.0)

        # 現在価格が上限を超える 2366.0 の場合
        tick = MagicMock()
        tick.bid = 2366.0
        tick.ask = 2366.5
        mock_mt5.symbol_info_tick.return_value = tick

        # ハーフクローズ済み状態にして、余分なクローズ注文を抑制
        self.manager.half_close_done = True
        self.manager.zone_entered = True  # fixture already touched the zone

        self.manager.last_m1_time = -60
        rates = self._get_mock_rates(15, 2370.0, 2360.0, 2366.0)
        mock_mt5.copy_rates_from_pos.return_value = rates
        mock_mt5.symbol_info.return_value.trade_stops_level = 0
        mock_mt5.symbol_info.return_value.point = .01
        mock_mt5.symbol_info.return_value.filling_mode = 2
        mock_sleep.side_effect = lambda seconds: (_ for _ in ()).throw(InterruptedError()) if seconds == 1 else None
        # ループを抜ける例外を受け取る前提で run_monitor を実行
        with self.assertRaises(BindingError):
            self.manager.run_monitor()

        # 1. 最良建値以外のポジション（pos_worst: 5002）が決済されていること
        # order_sendの呼び出し履歴をチェック
        calls = mock_mt5.order_send.call_args_list
        
        # 決済注文（pos_worstのクローズ）の検証
        close_call = [c for c in calls if c[0][0].get("action") == mock_mt5.TRADE_ACTION_DEAL]
        self.assertEqual(len(close_call), 1)
        self.assertEqual(close_call[0][0][0]["position"], 5002)

        # 2. 最良ポジション（pos_best: 5001）のSLが建値に設定されていること
        sl_call = [c for c in calls if c[0][0].get("action") == mock_mt5.TRADE_ACTION_SLTP]
        self.assertEqual(len(sl_call), 1)
        self.assertEqual(sl_call[0][0][0]["position"], 5001)
        self.assertEqual(sl_call[0][0][0]["sl"], 2340.0)

        # 3. 監視が終了していること (min_price = 0.0)
        self.assertEqual(self.state.min_price, 0.0)

    @patch('executor.time.sleep', side_effect=InterruptedError("Loop exit"))
    @patch('executor.mt5')
    def test_run_monitor_breakout_exit_buy_loss(self, mock_mt5, mock_sleep):
        """買いグリッドにてゾーン下限（min_price - buffer）を割り込んだ際、全ポジションと注文をクローズ（損切り）すること"""
        pos = MagicMock()
        pos.ticket = 5001
        pos.volume = 0.02
        pos.price_open = 2340.0
        pos.type = 0 # POSITION_TYPE_BUY

        mock_mt5.positions_get.return_value = [pos]
        
        # 未約定の指値注文
        order = MagicMock()
        order.ticket = 1001
        mock_mt5.orders_get.return_value = [order]
        
        mock_mt5.TRADE_RETCODE_DONE = 10009
        mock_mt5.order_send.return_value.retcode = 10009
        mock_mt5.TRADE_ACTION_REMOVE = 8
        mock_mt5.TRADE_ACTION_DEAL = 1

        # ATR = 10.0 (buffer = ATR * 0.5 = 5.0)
        # 下限 2340.0 - 5.0 = 2335.0
        mock_mt5.copy_rates_from_pos.return_value = self._get_mock_rates(15, 2355.0, 2345.0, 2350.0)

        # 現在価格が下限を下回る 2334.0 の場合
        tick = MagicMock()
        tick.bid = 2334.0
        tick.ask = 2334.5
        mock_mt5.symbol_info_tick.return_value = tick

        # ハーフクローズ済み状態にする
        self.manager.half_close_done = True
        self.manager.zone_entered = True  # fixture already touched the zone

        mock_mt5.positions_get.side_effect = [[pos], []]
        mock_mt5.symbol_info.return_value.filling_mode = 2
        with self.assertRaises(BindingError):
            self.manager.run_monitor()

        # 注文削除(TRADE_ACTION_REMOVE)とポジションクローズ(TRADE_ACTION_DEAL)が送られていること
        calls = mock_mt5.order_send.call_args_list
        
        # 指値キャンセル
        remove_calls = [c for c in calls if c[0][0].get("action") == mock_mt5.TRADE_ACTION_REMOVE]
        self.assertEqual(len(remove_calls), 1)
        self.assertEqual(remove_calls[0][0][0]["order"], 1001)

        # ポジションクローズ
        close_calls = [c for c in calls if c[0][0].get("action") == mock_mt5.TRADE_ACTION_DEAL]
        self.assertEqual(len(close_calls), 1)
        self.assertEqual(close_calls[0][0][0]["position"], 5001)

        # 監視が終了していること
        self.assertEqual(self.state.min_price, 0.0)

    @patch('executor.mt5')
    def test_sell_half_close_uses_ask_price(self, mock_mt5):
        """売りポジションの部分利確はAsk価格で利益判定・決済注文を行うこと"""
        self.state.update_zone(2340.0, 2360.0, "sell")
        self.state.is_new_request = False

        mock_position = MagicMock()
        mock_position.ticket = 5003
        mock_position.volume = 0.02
        mock_position.price_open = 2360.0
        mock_position.type = 1  # POSITION_TYPE_SELL

        mock_mt5.positions_get.return_value = [mock_position]
        mock_mt5.POSITION_TYPE_BUY = 0
        mock_mt5.ORDER_TYPE_BUY = 0
        mock_mt5.ORDER_TYPE_SELL = 1
        mock_mt5.TRADE_RETCODE_DONE = 10009
        mock_mt5.TRADE_ACTION_DEAL = 1
        mock_mt5.order_send.return_value.retcode = 10009
        mock_mt5.symbol_info.return_value.filling_mode = 2

        # Bid=2349.5 (幅10.5) でも Ask=2350.5 (幅9.5 < 10.0) ならまだ発火しない
        self.manager.check_and_execute_half_close(2349.5, ask_price=2350.5)
        mock_mt5.order_send.assert_not_called()
        self.assertFalse(self.manager.half_close_done)

        # Ask=2349.8 (幅10.2 >= 10.0) で発火し、注文価格にAskが使われる
        with patch.object(self.manager, 'send_discord_message') as mock_discord:
            self.manager.check_and_execute_half_close(2349.0, ask_price=2349.8)
        mock_mt5.order_send.assert_called_once()
        sent_request = mock_mt5.order_send.call_args[0][0]
        self.assertEqual(sent_request["type"], mock_mt5.ORDER_TYPE_BUY)
        self.assertEqual(sent_request["price"], 2349.8)
        self.assertTrue(self.manager.half_close_done)
        mock_discord.assert_called_once()

    @patch('executor.time.sleep')
    @patch('executor.mt5')
    def test_zone_entered_detected_via_existing_position(self, mock_mt5, mock_sleep):
        """急変動でゾーン内を通過済みでも建玉が存在すればzone_enteredが立ち損切りが発動すること"""
        pos = MagicMock()
        pos.ticket = 5004
        pos.volume = 0.02
        pos.price_open = 2345.0
        pos.type = 0  # POSITION_TYPE_BUY

        mock_mt5.orders_get.return_value = []
        mock_mt5.positions_get.side_effect = [[pos], [pos], []]
        mock_mt5.TRADE_RETCODE_DONE = 10009
        mock_mt5.order_send.return_value.retcode = 10009
        mock_mt5.TRADE_ACTION_DEAL = 1
        mock_mt5.POSITION_TYPE_BUY = 0
        mock_mt5.ORDER_TYPE_SELL = 1
        mock_mt5.symbol_info.return_value.filling_mode = 2
        mock_mt5.copy_rates_from_pos.return_value = self._get_mock_rates(15, 2355.0, 2345.0, 2350.0)

        # 最初からゾーン下限 - buffer (2335.0) を割っている
        tick = MagicMock()
        tick.bid = 2334.0
        tick.ask = 2334.5
        mock_mt5.symbol_info_tick.return_value = tick

        self.manager.half_close_done = True
        self.manager.zone_entered = False
        mock_sleep.side_effect = lambda s: (_ for _ in ()).throw(InterruptedError()) if s == 1 else None

        with patch.object(self.manager, 'send_discord_message') as mock_discord:
            with self.assertRaises(BindingError):
                self.manager.run_monitor()

        self.assertTrue(self.manager.zone_entered)
        self.assertEqual(self.state.min_price, 0.0)
        # 損切り通知 + ループ終了例外の異常停止通知
        self.assertTrue(any("損切り実行" in call.args[0] for call in mock_discord.call_args_list))

    def test_executor_does_not_drop_new_request_arriving_mid_execution(self):
        """発注処理中に新しいWebhookが到着してもis_new_requestが消されないこと"""
        self.state.update_zone(2340.0, 2360.0, "buy")
        req = self.state.claim_new_request()
        self.assertIsNotNone(req)
        _, _, _, first_version = req

        # 発注処理中に別スレッドから新しいゾーンが到着
        self.state.update_zone(2370.0, 2390.0, "sell")
        self.state.complete_request(first_version)

        # 新リクエストが取りこぼされず残っていること
        self.assertTrue(self.state.is_new_request)
        next_req = self.state.claim_new_request()
        self.assertEqual(next_req[:3], (2370.0, 2390.0, "sell"))

    @patch('executor.mt5')
    def test_guarded_failure_notifies_discord_once(self, mock_mt5):
        """ガード異常停止時にDiscord通知が1回だけ送信されること"""
        self.manager.binding.check.side_effect = BindingError("mismatch")
        with patch.object(self.manager, 'send_discord_message') as mock_discord:
            with self.assertRaises(BindingError):
                self.manager.place_grid_orders()
            with self.assertRaises(BindingError):
                self.manager.close_all_positions()
        mock_discord.assert_called_once()
        self.assertIn("異常停止", mock_discord.call_args[0][0])

    def test_setup_logging_writes_timestamped_file(self):
        """タイムスタンプ付きログファイルが出力されること"""
        import logging
        import re
        import tempfile
        from pathlib import Path
        from bot_logging import LOGGER_NAME, setup_logging, get_logger

        root = logging.getLogger(LOGGER_NAME)
        old_handlers = list(root.handlers)
        root.handlers.clear()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                setup_logging(log_dir=tmpdir, filename="test.log")
                get_logger("test").info("hello-log")
                for h in root.handlers:
                    h.flush()
                content = (Path(tmpdir) / "test.log").read_text(encoding="utf-8")
                self.assertRegex(content, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[INFO\] xau_grid_bot\.test: hello-log")
                for h in list(root.handlers):
                    h.close()
                    root.removeHandler(h)
        finally:
            root.handlers.extend(old_handlers)

    @patch('executor.time.sleep')
    @patch('executor.mt5')
    def test_breakout_exit_sltp_invalid_stops_does_not_stop_bot(self, mock_mt5, mock_sleep):
        """建値SL設定がInvalid stops(10016)で拒否されてもボットが異常停止せず処理を完了すること"""
        pos_best = MagicMock()
        pos_best.ticket = 7001
        pos_best.volume = 0.02
        pos_best.price_open = 3759.37
        pos_best.tp = 0.0
        pos_best.type = 0  # POSITION_TYPE_BUY

        mock_mt5.orders_get.return_value = []
        mock_mt5.positions_get.return_value = [pos_best]
        mock_mt5.TRADE_ACTION_SLTP = 6
        mock_mt5.TRADE_RETCODE_DONE = 10009
        mock_mt5.symbol_info.return_value.trade_stops_level = 0
        mock_mt5.symbol_info.return_value.point = 0.01

        tick = MagicMock()
        tick.bid = 3760.05
        tick.ask = 3760.20
        mock_mt5.symbol_info_tick.return_value = tick

        reject_res = MagicMock()
        reject_res.retcode = 10016  # INVALID_STOPS
        reject_res.comment = "Invalid stops"
        mock_mt5.order_send.return_value = reject_res

        with patch.object(self.manager, 'send_discord_message') as mock_discord:
            self.manager.handle_breakout_exit(is_buy=True)

        # ボット停止ラッチが呼ばれていないこと
        self.manager.binding.stop.assert_not_called()
        mock_discord.assert_called_once()
        self.assertIn("設定失敗 (retcode=10016)", mock_discord.call_args[0][0])

    @patch('executor.time.sleep')
    @patch('executor.mt5')
    def test_breakout_exit_close_retries_on_requote_and_succeeds(self, mock_mt5, mock_sleep):
        """決済注文でRequote(10004)が返った場合、最新ティックでリトライして成功すること"""
        pos_best = MagicMock(ticket=7101, volume=0.02, price_open=3750.0, tp=0.0, type=0)
        pos_worst = MagicMock(ticket=7102, volume=0.02, price_open=3755.0, tp=0.0, type=0)

        mock_mt5.orders_get.return_value = []
        mock_mt5.positions_get.side_effect = [[pos_best, pos_worst], [pos_best]]
        mock_mt5.POSITION_TYPE_BUY = 0
        mock_mt5.ORDER_TYPE_SELL = 1
        mock_mt5.TRADE_ACTION_DEAL = 1
        mock_mt5.TRADE_ACTION_SLTP = 6
        mock_mt5.TRADE_RETCODE_DONE = 10009
        mock_mt5.symbol_info.return_value.trade_stops_level = 0
        mock_mt5.symbol_info.return_value.point = 0.01
        mock_mt5.symbol_info.return_value.filling_mode = 2

        tick1 = MagicMock(bid=3760.0, ask=3760.2)
        tick2 = MagicMock(bid=3760.1, ask=3760.3)
        tick3 = MagicMock(bid=3760.2, ask=3760.4)
        mock_mt5.symbol_info_tick.side_effect = [tick1, tick2, tick3]

        requote = MagicMock(retcode=10004, comment="Requote")
        done = MagicMock(retcode=10009, comment="Done")
        mock_mt5.order_send.side_effect = [requote, done, done]

        with patch.object(self.manager, 'send_discord_message') as mock_discord:
            self.manager.handle_breakout_exit(is_buy=True)

        self.manager.binding.stop.assert_not_called()
        deal_calls = [c[0][0] for c in mock_mt5.order_send.call_args_list if c[0][0].get("action") == 1]
        self.assertEqual(len(deal_calls), 2)
        self.assertEqual(deal_calls[0]["price"], 3760.0)
        self.assertEqual(deal_calls[1]["price"], 3760.1)
        mock_discord.assert_called_once()

    @patch('executor.mt5')
    def test_allow_nonfatal_reject_still_stops_on_none_result(self, mock_mt5):
        """allow_nonfatal_reject=Trueでも結果がNone(成否不明)なら必ず停止ラッチすること"""
        mock_mt5.order_send.return_value = None
        with self.assertRaises(BindingError):
            self.manager.send({"action": 6}, allow_nonfatal_reject=True)
        self.manager.binding.stop.assert_called_once()

    @patch('executor.time.sleep')
    @patch('executor.mt5')
    def test_half_close_triggers_after_breakout_zone_cleared(self, mock_mt5, mock_sleep):
        """ブレイクアウト利確でmin_price=0.0になった後も残存ポジションの半分利確が発動すること"""
        self.state.update_zone(3750.0, 3760.0, "buy")
        self.state.is_new_request = False
        self.state.clear_zone()
        self.assertEqual(self.state.min_price, 0.0)

        pos = MagicMock()
        pos.ticket = 5010
        pos.volume = 0.02
        pos.price_open = 3760.0
        pos.type = 0  # POSITION_TYPE_BUY

        mock_mt5.positions_get.return_value = [pos]
        mock_mt5.POSITION_TYPE_BUY = 0
        mock_mt5.ORDER_TYPE_SELL = 1
        mock_mt5.TRADE_ACTION_DEAL = 1
        mock_mt5.TRADE_RETCODE_DONE = 10009
        mock_mt5.order_send.return_value.retcode = 10009
        mock_mt5.symbol_info.return_value.filling_mode = 2

        tick = MagicMock()
        tick.bid = 3770.5  # +10.5 >= 10.0
        tick.ask = 3771.0
        mock_mt5.symbol_info_tick.return_value = tick

        self.manager.half_close_done = False
        mock_sleep.side_effect = InterruptedError("Loop exit")

        with patch.object(self.manager, 'send_discord_message') as mock_discord:
            with self.assertRaises(BindingError):
                self.manager.run_monitor()

        mock_mt5.order_send.assert_called_once()
        sent_request = mock_mt5.order_send.call_args[0][0]
        self.assertEqual(sent_request["position"], 5010)
        self.assertEqual(sent_request["volume"], 0.01)
        self.assertEqual(sent_request["price"], 3770.5)
        self.assertTrue(self.manager.half_close_done)
        self.assertTrue(any("部分利確" in call.args[0] for call in mock_discord.call_args_list))

    @patch('executor.time.sleep')
    @patch('executor.mt5')
    def test_breakout_exit_pending_cancel_race_filled_does_not_stop_bot(self, mock_mt5, mock_sleep):
        """指値キャンセル中にちょうど約定してInvalid request(10013)が返った場合、未約定注文が消えていれば停止せず後続の建玉管理へ進むこと"""
        order1 = MagicMock(ticket=9001)
        order2 = MagicMock(ticket=9002)
        pos_filled = MagicMock(ticket=9002, volume=0.02, price_open=3678.73, tp=0.0, type=0)

        # 初回 orders_get は2件、9002 のキャンセル拒否後の再確認 orders_get は空（約定済み）
        mock_mt5.orders_get.side_effect = [[order1, order2], []]
        mock_mt5.positions_get.return_value = [pos_filled]
        mock_mt5.TRADE_ACTION_REMOVE = 8
        mock_mt5.TRADE_ACTION_SLTP = 6
        mock_mt5.TRADE_RETCODE_DONE = 10009
        mock_mt5.symbol_info.return_value.trade_stops_level = 0
        mock_mt5.symbol_info.return_value.point = 0.01

        tick = MagicMock(bid=3679.50, ask=3679.70)
        mock_mt5.symbol_info_tick.return_value = tick

        done = MagicMock(retcode=10009, comment="Done")
        race_reject = MagicMock(retcode=10013, comment="Invalid request")
        mock_mt5.order_send.side_effect = [done, race_reject, done]

        with patch.object(self.manager, 'send_discord_message') as mock_discord:
            self.manager.handle_breakout_exit(is_buy=True)

        self.manager.binding.stop.assert_not_called()
        sl_calls = [c[0][0] for c in mock_mt5.order_send.call_args_list if c[0][0].get("action") == 6]
        self.assertEqual(len(sl_calls), 1)
        self.assertEqual(sl_calls[0]["position"], 9002)
        self.assertEqual(sl_calls[0]["sl"], 3678.73)
        mock_discord.assert_called_once()

    @patch('executor.time.sleep')
    @patch('executor.mt5')
    def test_pending_cancel_reject_when_order_still_remains_stops_bot(self, mock_mt5, mock_sleep):
        """指値キャンセルが拒否され、再確認でも未約定注文が残存している場合は異常停止ガードが作動すること"""
        order1 = MagicMock(ticket=9010)
        mock_mt5.orders_get.side_effect = [[order1], [order1]]
        mock_mt5.TRADE_ACTION_REMOVE = 8

        reject = MagicMock(retcode=10013, comment="Invalid request")
        mock_mt5.order_send.return_value = reject

        with patch.object(self.manager, 'send_discord_message'):
            with self.assertRaises(BindingError):
                self.manager.handle_breakout_exit(is_buy=True)

        self.assertTrue(self.manager.binding.stop.called)

if __name__ == '__main__':
    unittest.main()
