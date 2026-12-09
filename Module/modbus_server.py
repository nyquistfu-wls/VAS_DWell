#!/usr/bin/env python3
# VAS_DWell.py 內建的 Modbus TCP Server，供外部 PLC/SCADA 連進來讀取警報 coil 狀態。
# 警報觸發時，對應攝影機 (DWell.json 裡的 modbus_address) 的 coil 短暫 set "1"，
# 1 秒後自動 reset "0" (規格來源: MarkDown/VAS_DWell.md 第二、九節)。
#
# 用 pymodbus 的 StartTcpServer 在背景執行緒跑 (內部是 asyncio.run，會佔用呼叫它的那個執行緒，
# 所以只能丟進 daemon thread 跑，不能在主執行緒呼叫)。
#
# zero_mode=True：setValues() 傳入的 address 不會被 pymodbus 內部 +1，讓 DWell.json 設定的
# modbus_address 直接對應 protocol address，外部 PLC/SCADA 端設定讀取位址時也要用同一套
# (protocol address，即 0-based)，不要套用傳統 Modicon 1-based 命名習慣多加 1。

from __future__ import annotations

import socket
import threading

from pymodbus.datastore import ModbusSequentialDataBlock, ModbusServerContext, ModbusSlaveContext
from pymodbus.server import StartTcpServer

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 502
DEFAULT_COIL_COUNT = 256
PULSE_SECONDS = 1.0

_COIL_FC = 1  # function code 1 = coils


class ModbusAlarmServer:
    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        coil_count: int = DEFAULT_COIL_COUNT,
    ):
        self.host = host
        self.port = port
        self._coil_count = coil_count
        self._store = ModbusSlaveContext(
            co=ModbusSequentialDataBlock(0, [0] * coil_count), zero_mode=True
        )
        self._context = ModbusServerContext(slaves=self._store, single=True)
        self._lock = threading.Lock()

    def start(self) -> None:
        """啟動 Modbus TCP Server (背景 daemon thread)。

        StartTcpServer 內部是 asyncio.run()，真正 bind socket 的動作發生在背景執行緒裡；
        若埠號被佔用/沒有權限，OSError 會丟在那個執行緒內部收不到，呼叫端只會看到伺服器
        悄悄沒啟動成功。所以先在呼叫端這裡同步做一次 bind 測試，能盡早、正確地把 OSError
        丟給呼叫端處理，再把 socket 關掉讓背景執行緒裡的 asyncio server 真正接手監聽。
        """
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind((self.host, self.port))
        finally:
            probe.close()

        threading.Thread(
            target=StartTcpServer,
            kwargs={"context": self._context, "address": (self.host, self.port)},
            daemon=True,
            name="modbus_tcp_server",
        ).start()

    def pulse_coil(self, address: int, duration: float = PULSE_SECONDS) -> None:
        """把指定 coil address 設成 1，duration 秒後自動 reset 回 0 (非阻塞，不擋住呼叫端)。"""
        if not 0 <= address < self._coil_count:
            print(
                f"警告: modbus coil address {address} 超出範圍 (0~{self._coil_count - 1})，略過",
                flush=True,
            )
            return

        with self._lock:
            self._store.setValues(_COIL_FC, address, [True])

        def _reset() -> None:
            with self._lock:
                self._store.setValues(_COIL_FC, address, [False])

        threading.Timer(duration, _reset).start()
