#!/usr/bin/env python3
"""Modbus TCP server with a GUI, for Luxriot VMS 1.33+ 的 Modbus 整合.

啟動後本機會開一個 Modbus TCP server（預設埠 502），讓 Luxriot VMS 以 Modbus TCP
client 的身份連進來讀取 8 個 coil (bit 1~8) 的狀態。視窗上的按鍵可手動把每個 bit
在 0/1 之間切換（模擬輸入訊號），並顯示本機 IP 與目前連線中的 VMS server IP。

用法:
    python VMS_Modbus.py
    python VMS_Modbus.py --port 502
"""
import argparse
import asyncio
import socket
import threading
import tkinter as tk
from tkinter import messagebox

from pymodbus.datastore import (
    ModbusSequentialDataBlock,
    ModbusServerContext,
    ModbusSlaveContext,
)
from pymodbus.server import ModbusTcpServer

BIT_COUNT = 8


def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class ModbusServerThread(threading.Thread):
    """在獨立執行緒跑 pymodbus 的 asyncio TCP server，讓 GUI 主執行緒不被卡住。"""

    def __init__(self, host, port, coil_block):
        super().__init__(daemon=True)
        self.host = host
        self.port = port
        self.coil_block = coil_block
        self.loop = None
        self.server = None
        self.ready = threading.Event()
        self.error = None

    def run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._serve())
        except OSError as exc:
            self.error = exc
        finally:
            self.ready.set()
            self.loop.close()

    async def _serve(self):
        slave_ctx = ModbusSlaveContext(co=self.coil_block, zero_mode=True)
        context = ModbusServerContext(slaves=slave_ctx, single=True)
        self.server = ModbusTcpServer(context, address=(self.host, self.port))
        await self.server.listen()
        self.ready.set()
        await self.server.serving

    def connected_client_ips(self):
        server = self.server
        if not server:
            return []
        ips = []
        try:
            connections = list(server.active_connections.values())
        except RuntimeError:
            return []
        for proto in connections:
            try:
                peer = proto.transport.get_extra_info("peername")
            except Exception:
                peer = None
            if peer:
                ips.append(peer[0])
        return ips

    def stop(self):
        if self.loop is None or self.server is None:
            return
        fut = asyncio.run_coroutine_threadsafe(self.server.shutdown(), self.loop)
        try:
            fut.result(timeout=3)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.join(timeout=3)


class ModbusApp:
    def __init__(self, root, host, port):
        self.root = root
        self.host = host
        self.port = port
        self.lock = threading.Lock()
        self.coil_block = ModbusSequentialDataBlock(0, [0] * BIT_COUNT)
        self.bit_vars = [tk.IntVar(value=0) for _ in range(BIT_COUNT)]
        self.bit_buttons = []
        self.reset_jobs = [None] * BIT_COUNT

        root.title("Luxriot VMS Modbus 工具")
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        info_frame = tk.Frame(root, padx=10, pady=10)
        info_frame.pack(fill="x")
        tk.Label(info_frame, text=f"本機 IP: {get_local_ip()}").pack(anchor="w")
        self.status_var = tk.StringVar(value=f"Modbus TCP Server 啟動中... (port {port})")
        tk.Label(info_frame, textvariable=self.status_var).pack(anchor="w")

        bits_frame = tk.LabelFrame(root, text="Bit 1~8 (點擊設為 1，0.5 秒後自動歸 0)", padx=10, pady=10)
        bits_frame.pack(fill="x", padx=10, pady=5)
        for i in range(BIT_COUNT):
            btn = tk.Button(
                bits_frame,
                text=f"Bit {i + 1}\n0",
                width=8,
                height=3,
                command=lambda idx=i: self.pulse_bit(idx),
            )
            btn.grid(row=0, column=i, padx=3)
            self.bit_buttons.append(btn)

        clients_frame = tk.LabelFrame(root, text="連線中的 VMS Server", padx=10, pady=10)
        clients_frame.pack(fill="both", expand=True, padx=10, pady=5)
        self.clients_var = tk.StringVar(value="(尚無連線)")
        tk.Label(clients_frame, textvariable=self.clients_var, justify="left", anchor="nw").pack(
            fill="both", expand=True
        )

        self.server_thread = ModbusServerThread(self.host, self.port, self.coil_block)
        self.server_thread.start()
        self.root.after(200, self.check_server_started)

    def check_server_started(self):
        if not self.server_thread.ready.is_set():
            self.root.after(200, self.check_server_started)
            return
        if self.server_thread.error is not None:
            self.status_var.set(f"啟動失敗: {self.server_thread.error}")
            messagebox.showerror("Modbus Server 啟動失敗", str(self.server_thread.error))
            return
        self.status_var.set(f"Modbus TCP Server 監聽中 (0.0.0.0:{self.port})")
        self.poll_clients()

    def pulse_bit(self, idx):
        if self.reset_jobs[idx] is not None:
            self.root.after_cancel(self.reset_jobs[idx])
        self.set_bit(idx, 1)
        self.reset_jobs[idx] = self.root.after(500, self.reset_bit, idx)

    def reset_bit(self, idx):
        self.reset_jobs[idx] = None
        self.set_bit(idx, 0)

    def set_bit(self, idx, value):
        with self.lock:
            self.bit_vars[idx].set(value)
            self.coil_block.setValues(idx, [value])
        self.bit_buttons[idx].config(text=f"Bit {idx + 1}\n{value}")

    def poll_clients(self):
        ips = self.server_thread.connected_client_ips()
        self.clients_var.set("\n".join(ips) if ips else "(尚無連線)")
        self.root.after(1000, self.poll_clients)

    def on_close(self):
        self.status_var.set("關閉中...")
        self.server_thread.stop()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description="Luxriot VMS Modbus TCP server 工具")
    parser.add_argument("--host", default="0.0.0.0", help="綁定位址，預設 0.0.0.0（所有網卡）")
    parser.add_argument("--port", type=int, default=502, help="Modbus TCP 埠號，預設 502")
    args = parser.parse_args()

    root = tk.Tk()
    ModbusApp(root, args.host, args.port)
    root.mainloop()


if __name__ == "__main__":
    main()
