import hashlib
import json
import socket
import threading
import tkinter as tk
from tkinter import ttk, messagebox

try:
    import mido
except ImportError:
    mido = None

EPSON_PORT = 3629
PJLINK_PORT = 4352
TIMEOUT = 3.0
EPSON_HANDSHAKE = bytes.fromhex("45 53 43 2F 56 50 2E 6E 65 74 10 03 00 00 00 00")
CONFIG_FILE = "projector_control_midi.json"

# MIDI is deliberately assigned only to A/V MUTE actions.
MIDI_ACTIONS = [
    ("Epson EB-G7800 — MUTE ON", "p1_on"),
    ("Epson EB-G7800 — MUTE OFF", "p1_off"),
    ("Epson EB-L1755U — MUTE ON", "p2_on"),
    ("Epson EB-L1755U — MUTE OFF", "p2_off"),
    ("Christie LW720 — MUTE ON", "p3_on"),
    ("Christie LW720 — MUTE OFF", "p3_off"),
    ("Все проекторы — MUTE ON", "all_on"),
    ("Все проекторы — MUTE OFF", "all_off"),
]

DEFAULT_MIDI = {
    key: {"note": 60 + i, "channel": 1}
    for i, (_, key) in enumerate(MIDI_ACTIONS)
}


class MidiOutput:
    def __init__(self):
        self.port = None
        self.port_name = None

    @staticmethod
    def available_ports():
        if mido is None:
            return []
        try:
            return mido.get_output_names()
        except Exception:
            return []

    def close(self):
        if self.port is not None:
            try:
                self.port.close()
            except Exception:
                pass
        self.port = None
        self.port_name = None

    def open(self, port_name):
        if mido is None:
            raise RuntimeError(
                "Не установлены MIDI-библиотеки. Выполните:\n"
                "py -m pip install mido python-rtmidi"
            )
        if not port_name:
            raise RuntimeError("Выберите MIDI-порт.")
        if self.port is not None and self.port_name == port_name:
            return
        self.close()
        self.port = mido.open_output(port_name)
        self.port_name = port_name

    def send_note(self, port_name, note, channel):
        self.open(port_name)
        ch = int(channel) - 1
        note = int(note)
        if not 0 <= note <= 127:
            raise ValueError("Номер MIDI-ноты должен быть от 0 до 127.")
        if not 0 <= ch <= 15:
            raise ValueError("MIDI-канал должен быть от 1 до 16.")
        self.port.send(mido.Message("note_on", note=note, velocity=127, channel=ch))
        self.port.send(mido.Message("note_off", note=note, velocity=0, channel=ch))


class MidiInput:
    """Receives MIDI notes from Resolume."""
    def __init__(self):
        self.port = None
        self.port_name = None

    @staticmethod
    def available_ports():
        if mido is None:
            return []
        try:
            return mido.get_input_names()
        except Exception:
            return []

    def close(self):
        if self.port is not None:
            try:
                self.port.close()
            except Exception:
                pass
        self.port = None
        self.port_name = None

    def open(self, port_name, callback):
        if mido is None:
            raise RuntimeError("Не установлены mido/python-rtmidi.")
        if not port_name:
            raise RuntimeError("Выберите MIDI-вход.")
        if self.port is not None and self.port_name == port_name:
            return
        self.close()
        def receive(message):
            if message.type == "note_on" and message.velocity > 0:
                callback(int(message.note), int(message.channel) + 1)
        self.port = mido.open_input(port_name, callback=receive)
        self.port_name = port_name


class EpsonProjector:
    def __init__(self, ip):
        self.ip = ip.strip()

    def _session(self):
        s = socket.create_connection((self.ip, EPSON_PORT), timeout=TIMEOUT)
        s.settimeout(TIMEOUT)
        s.sendall(EPSON_HANDSHAKE)
        reply = s.recv(64)
        if not reply.startswith(b"ESC/VP.net"):
            s.close()
            raise RuntimeError(f"Неверный ответ ESC/VP.net: {reply!r}")
        if len(reply) >= 16 and reply[14] not in (0x20, 0x00):
            status = reply[14]
            s.close()
            raise RuntimeError(f"ESC/VP.net отказ, код 0x{status:02X}")
        return s

    def command(self, cmd):
        with self._session() as s:
            s.sendall(cmd.encode("ascii") + b"\r")
            data = b""
            while len(data) < 512:
                chunk = s.recv(128)
                if not chunk:
                    break
                data += chunk
                if b":" in data:
                    break
            return data.decode("ascii", errors="replace").strip()

    def power_status(self):
        return self.command("PWR?")

    def mute_status(self):
        return self.command("MUTE?")


class PJLinkProjector:
    """PJLink Class 1 client for Christie LW720."""
    def __init__(self, ip, password=""):
        self.ip = ip.strip()
        self.password = password

    def command(self, command):
        with socket.create_connection((self.ip, PJLINK_PORT), timeout=TIMEOUT) as s:
            s.settimeout(TIMEOUT)
            greeting = s.recv(128).decode("ascii", errors="replace").strip()
            prefix = ""
            if greeting.startswith("PJLINK 1 "):
                challenge = greeting.split(" ", 2)[2].strip()
                if not self.password:
                    raise RuntimeError("PJLink требует пароль")
                prefix = hashlib.md5((challenge + self.password).encode("utf-8")).hexdigest()
            elif not greeting.startswith("PJLINK 0"):
                raise RuntimeError(f"Неожиданный ответ PJLink: {greeting}")
            payload = prefix + "%1" + command + "\r"
            s.sendall(payload.encode("ascii"))
            data = b""
            while len(data) < 512:
                chunk = s.recv(128)
                if not chunk:
                    break
                data += chunk
                if b"\r" in data:
                    break
            response = data.decode("ascii", errors="replace").strip()
            if "ERRA" in response:
                raise RuntimeError("Ошибка авторизации PJLink")
            return response

    def power_status(self):
        return self.command("POWR ?")

    def mute_status(self):
        return self.command("AVMT ?")


class EpsonPanel(ttk.LabelFrame):
    def __init__(self, master, app, name, default_ip, midi_prefix):
        super().__init__(master, text=name, padding=12)
        self.app = app
        self.midi_prefix = midi_prefix
        self.ip_var = tk.StringVar(value=default_ip)
        self.status_var = tk.StringVar(value="Не проверен")

        ttk.Label(self, text="IP:").grid(row=0, column=0, sticky="w")
        ttk.Entry(self, textvariable=self.ip_var, width=18).grid(
            row=0, column=1, columnspan=2, sticky="ew", padx=(6, 0)
        )
        ttk.Label(self, textvariable=self.status_var).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(8, 10)
        )

        ttk.Button(self, text="ВКЛ", command=lambda: self.run("PWR ON")).grid(
            row=2, column=0, sticky="ew", padx=2, pady=2
        )
        ttk.Button(self, text="ВЫКЛ", command=lambda: self.run("PWR OFF")).grid(
            row=2, column=1, sticky="ew", padx=2, pady=2
        )
        ttk.Button(self, text="СТАТУС", command=self.refresh).grid(
            row=2, column=2, sticky="ew", padx=2, pady=2
        )
        ttk.Button(self, text="A/V MUTE ON", command=lambda: self.mute("ON")).grid(
            row=3, column=0, columnspan=3, sticky="ew", padx=2, pady=(8, 2)
        )
        ttk.Button(self, text="A/V MUTE OFF", command=lambda: self.mute("OFF")).grid(
            row=4, column=0, columnspan=3, sticky="ew", padx=2, pady=2
        )
        for c in range(3):
            self.columnconfigure(c, weight=1)

    def projector(self):
        return EpsonProjector(self.ip_var.get())

    def run(self, cmd):
        def worker():
            try:
                self.after(0, self.status_var.set, "Отправка команды…")
                response = self.projector().command(cmd)
                self.after(0, self.status_var.set, f"OK: {response or cmd}")
            except Exception as e:
                self.after(0, self.status_var.set, f"Ошибка: {e}")
        threading.Thread(target=worker, daemon=True).start()

    def mute(self, state, send_midi=True):
        cmd = f"MUTE {state}"
        action = f"{self.midi_prefix}_{'on' if state == 'ON' else 'off'}"
        def worker():
            try:
                response = self.projector().command(cmd)
                self.after(0, self.status_var.set, f"OK: {response or cmd}")
            except Exception as e:
                self.after(0, self.status_var.set, f"Ошибка проектора: {e}")
            if send_midi:
                self.app.send_midi_action(action)
        threading.Thread(target=worker, daemon=True).start()

    def refresh(self):
        def worker():
            try:
                p = self.projector()
                self.after(0, self.status_var.set, f"{p.power_status()}   {p.mute_status()}")
            except Exception as e:
                self.after(0, self.status_var.set, f"OFFLINE: {e}")
        threading.Thread(target=worker, daemon=True).start()


class ChristiePanel(ttk.LabelFrame):
    def __init__(self, master, app, default_ip):
        super().__init__(master, text="Christie LW720", padding=12)
        self.app = app
        self.ip_var = tk.StringVar(value=default_ip)
        self.password_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value="Не проверен")

        ttk.Label(self, text="IP:").grid(row=0, column=0, sticky="w")
        ttk.Entry(self, textvariable=self.ip_var, width=18).grid(
            row=0, column=1, columnspan=2, sticky="ew", padx=(6, 0)
        )
        ttk.Label(self, text="PJLink пароль:").grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(self, textvariable=self.password_var, show="*", width=18).grid(
            row=1, column=1, columnspan=2, sticky="ew", padx=(6, 0), pady=(6, 0)
        )
        ttk.Label(self, textvariable=self.status_var).grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(8, 10)
        )
        ttk.Button(self, text="ВКЛ", command=lambda: self.run("POWR 1")).grid(
            row=3, column=0, sticky="ew", padx=2, pady=2
        )
        ttk.Button(self, text="ВЫКЛ", command=lambda: self.run("POWR 0")).grid(
            row=3, column=1, sticky="ew", padx=2, pady=2
        )
        ttk.Button(self, text="СТАТУС", command=self.refresh).grid(
            row=3, column=2, sticky="ew", padx=2, pady=2
        )
        ttk.Button(self, text="MUTE ON", command=lambda: self.mute("ON")).grid(
            row=4, column=0, columnspan=3, sticky="ew", padx=2, pady=(8, 2)
        )
        ttk.Button(self, text="MUTE OFF", command=lambda: self.mute("OFF")).grid(
            row=5, column=0, columnspan=3, sticky="ew", padx=2, pady=2
        )
        for c in range(3):
            self.columnconfigure(c, weight=1)

    def projector(self):
        return PJLinkProjector(self.ip_var.get(), self.password_var.get())

    def run(self, cmd):
        def worker():
            try:
                self.after(0, self.status_var.set, "Отправка команды…")
                response = self.projector().command(cmd)
                self.after(0, self.status_var.set, f"OK: {response}")
            except Exception as e:
                self.after(0, self.status_var.set, f"Ошибка: {e}")
        threading.Thread(target=worker, daemon=True).start()

    def mute(self, state, send_midi=True):
        cmd = "AVMT 31" if state == "ON" else "AVMT 30"
        action = f"p3_{'on' if state == 'ON' else 'off'}"
        def worker():
            try:
                response = self.projector().command(cmd)
                self.after(0, self.status_var.set, f"OK: {response}")
            except Exception as e:
                self.after(0, self.status_var.set, f"Ошибка: {e}")
            if send_midi:
                self.app.send_midi_action(action)
        threading.Thread(target=worker, daemon=True).start()

    def refresh(self):
        def worker():
            try:
                p = self.projector()
                self.after(0, self.status_var.set, f"{p.power_status()}   {p.mute_status()}")
            except Exception as e:
                self.after(0, self.status_var.set, f"OFFLINE: {e}")
        threading.Thread(target=worker, daemon=True).start()


class MidiSettings(ttk.LabelFrame):
    def __init__(self, master, app):
        super().__init__(master, text="MIDI → Resolume (только A/V Mute)", padding=10)
        self.app = app
        self.port_var = tk.StringVar()
        self.input_port_var = tk.StringVar()
        self.status_var = tk.StringVar(value="MIDI не подключён")
        top = ttk.Frame(self)
        top.pack(fill="x", pady=(0, 8))
        ttk.Label(top, text="MIDI ВХОД (Resolume → программа):").grid(row=0, column=0, sticky="w")
        self.input_box = ttk.Combobox(top, textvariable=self.input_port_var, state="readonly", width=42)
        self.input_box.grid(row=0, column=1, padx=6, pady=2, sticky="w")
        ttk.Button(top, text="Подключить вход", command=self.connect_input).grid(row=0, column=2, padx=4)
        ttk.Label(top, text="MIDI ВЫХОД (программа → Resolume):").grid(row=1, column=0, sticky="w")
        self.port_box = ttk.Combobox(top, textvariable=self.port_var, state="readonly", width=42)
        self.port_box.grid(row=1, column=1, padx=6, pady=2, sticky="w")
        ttk.Button(top, text="Проверить выход", command=self.test_port).grid(row=1, column=2, padx=4)
        ttk.Button(top, text="Обновить порты", command=self.refresh_ports).grid(row=2, column=1, sticky="w", padx=6, pady=3)

        grid = ttk.Frame(self)
        grid.pack(fill="x")
        headers = ["Действие", "Note (0–127)", "Канал (1–16)", "Тест"]
        for col, header in enumerate(headers):
            ttk.Label(grid, text=header, font=("Segoe UI", 9, "bold")).grid(
                row=0, column=col, sticky="w", padx=4, pady=3
            )
        self.vars = {}
        for row, (label, key) in enumerate(MIDI_ACTIONS, start=1):
            ttk.Label(grid, text=label).grid(row=row, column=0, sticky="w", padx=4, pady=2)
            note_var = tk.StringVar(value=str(app.midi_config[key]["note"]))
            channel_var = tk.StringVar(value=str(app.midi_config[key]["channel"]))
            self.vars[key] = (note_var, channel_var)
            ttk.Spinbox(grid, from_=0, to=127, textvariable=note_var, width=8).grid(
                row=row, column=1, sticky="w", padx=4, pady=2
            )
            ttk.Spinbox(grid, from_=1, to=16, textvariable=channel_var, width=8).grid(
                row=row, column=2, sticky="w", padx=4, pady=2
            )
            ttk.Button(grid, text="Отправить тест", command=lambda k=key: self.test_action(k)).grid(
                row=row, column=3, padx=4, pady=2
            )
        ttk.Button(self, text="Сохранить MIDI-настройки", command=self.save).pack(
            anchor="e", pady=(8, 4)
        )
        ttk.Label(self, textvariable=self.status_var).pack(anchor="w")

    def refresh_ports(self):
        outputs = MidiOutput.available_ports()
        inputs = MidiInput.available_ports()
        self.port_box["values"] = outputs
        self.input_box["values"] = inputs
        self.port_var.set(self.app.midi_port_name if self.app.midi_port_name in outputs else (outputs[0] if outputs else ""))
        self.input_port_var.set(self.app.midi_input_port_name if self.app.midi_input_port_name in inputs else (inputs[0] if inputs else ""))
        if mido is None:
            self.status_var.set("Не установлены mido/python-rtmidi.")
        else:
            self.status_var.set(f"MIDI: входов {len(inputs)}, выходов {len(outputs)}")

    def connect_input(self):
        try:
            name = self.input_port_var.get()
            self.app.midi_input.open(name, self.app.handle_midi_note)
            self.app.midi_input_port_name = name
            self.app.save_config()
            self.status_var.set(f"MIDI-вход подключён: {name}")
        except Exception as e:
            messagebox.showerror("MIDI-вход", str(e))

    def save(self):
        try:
            new_config = {}
            for key, (note_var, channel_var) in self.vars.items():
                note = int(note_var.get())
                channel = int(channel_var.get())
                if not 0 <= note <= 127 or not 1 <= channel <= 16:
                    raise ValueError("Нота: 0–127, канал: 1–16.")
                new_config[key] = {"note": note, "channel": channel}
            self.app.midi_config = new_config
            self.app.midi_port_name = self.port_var.get()
            self.app.midi_input_port_name = self.input_port_var.get()
            self.app.save_config()
            self.app.midi.close()
            if self.app.midi_input_port_name:
                self.app.midi_input.open(self.app.midi_input_port_name, self.app.handle_midi_note)
                self.status_var.set(f"MIDI-вход подключён: {self.app.midi_input_port_name}")
            else:
                self.status_var.set("Настройки сохранены. Выберите MIDI-вход и подключите его.")
        except Exception as e:
            messagebox.showerror("MIDI", str(e))

    def test_port(self):
        try:
            self.app.midi.open(self.port_var.get())
            self.app.midi_port_name = self.port_var.get()
            self.status_var.set(f"Подключено: {self.port_var.get()}")
        except Exception as e:
            messagebox.showerror("MIDI", str(e))

    def test_action(self, key):
        try:
            self.save()
            self.app.send_midi_action(key, report=True)
        except Exception as e:
            messagebox.showerror("MIDI", str(e))


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Theater Projector Control")
        self.geometry("1180x850")
        self.minsize(1050, 760)
        self.midi = MidiOutput()
        self.midi_input = MidiInput()
        self.midi_port_name = ""
        self.midi_input_port_name = ""
        self.midi_config = DEFAULT_MIDI.copy()
        self.midi_config = {k: dict(v) for k, v in self.midi_config.items()}
        self.load_config()

        ttk.Label(self, text="Theater Projector Control",
                  font=("Segoe UI", 18, "bold")).pack(pady=(12, 3))
        ttk.Label(self, text="2 × Epson ESC/VP.net + Christie LW720 PJLink").pack(pady=(0, 8))

        body = ttk.Frame(self, padding=(12, 0))
        body.pack(fill="x", expand=False)
        self.p1 = EpsonPanel(body, self, "Epson EB-G7800", "192.168.1.50", "p1")
        self.p2 = EpsonPanel(body, self, "Epson EB-L1755U", "192.168.1.60", "p2")
        self.p3 = ChristiePanel(body, self, "192.168.1.70")
        self.p1.grid(row=0, column=0, sticky="nsew", padx=5)
        self.p2.grid(row=0, column=1, sticky="nsew", padx=5)
        self.p3.grid(row=0, column=2, sticky="nsew", padx=5)
        for c in range(3):
            body.columnconfigure(c, weight=1)

        allbox = ttk.LabelFrame(self, text="Все 3 проектора", padding=9)
        allbox.pack(fill="x", padx=18, pady=8)
        ttk.Button(allbox, text="MUTE ON — ВСЕ", command=self.all_mute_on).pack(
            side="left", fill="x", expand=True, padx=4
        )
        ttk.Button(allbox, text="MUTE OFF — ВСЕ", command=self.all_mute_off).pack(
            side="left", fill="x", expand=True, padx=4
        )

        self.midi_settings = MidiSettings(self, self)
        self.midi_settings.pack(fill="both", expand=True, padx=18, pady=8)

        ttk.Label(self, text=(
            "Resolume → MIDI ВХОД программы → A/V MUTE проекторов. "
            "MIDI ВЫХОД программы можно использовать для обратной отправки команд в Resolume."
        ), wraplength=1100).pack(pady=(0, 10))

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.midi_settings.refresh_ports()

    def load_config(self):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.midi_port_name = data.get("port", "")
            self.midi_input_port_name = data.get("input_port", "")
            for key in self.midi_config:
                if key in data.get("actions", {}):
                    self.midi_config[key].update(data["actions"][key])
        except FileNotFoundError:
            pass
        except Exception:
            pass

    def save_config(self):
        data = {"port": self.midi_port_name, "input_port": self.midi_input_port_name, "actions": self.midi_config}
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def send_midi_action(self, key, report=False):
        try:
            cfg = self.midi_config[key]
            port = self.midi_port_name
            if not port:
                raise RuntimeError("MIDI-порт не выбран. Настройте его в разделе MIDI.")
            self.midi.send_note(port, cfg["note"], cfg["channel"])
            if report:
                messagebox.showinfo("MIDI", f"Отправлена Note {cfg['note']} / канал {cfg['channel']}.")
        except Exception as e:
            if report:
                messagebox.showerror("MIDI", str(e))
            else:
                print(f"MIDI {key}: {e}")

    def handle_midi_note(self, note, channel):
        for key, cfg in self.midi_config.items():
            if int(cfg.get("note", -1)) == note and int(cfg.get("channel", -1)) == channel:
                self.after(0, self.execute_midi_action, key)

    def execute_midi_action(self, key):
        actions = {
            "p1_on": lambda: self.p1.mute("ON", send_midi=False),
            "p1_off": lambda: self.p1.mute("OFF", send_midi=False),
            "p2_on": lambda: self.p2.mute("ON", send_midi=False),
            "p2_off": lambda: self.p2.mute("OFF", send_midi=False),
            "p3_on": lambda: self.p3.mute("ON", send_midi=False),
            "p3_off": lambda: self.p3.mute("OFF", send_midi=False),
            "all_on": lambda: self.all_mute_on(send_midi=False),
            "all_off": lambda: self.all_mute_off(send_midi=False),
        }
        action = actions.get(key)
        if action:
            action()

    def all_mute_on(self, send_midi=True):
        self.p1.mute("ON", send_midi=False)
        self.p2.mute("ON", send_midi=False)
        self.p3.mute("ON", send_midi=False)
        if send_midi:
            self.send_midi_action("all_on")

    def all_mute_off(self, send_midi=True):
        self.p1.mute("OFF", send_midi=False)
        self.p2.mute("OFF", send_midi=False)
        self.p3.mute("OFF", send_midi=False)
        if send_midi:
            self.send_midi_action("all_off")

    def on_close(self):
        self.midi.close()
        self.midi_input.close()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
