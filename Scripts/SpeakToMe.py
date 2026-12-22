import queue
import socketserver
import threading
import time
import customtkinter as ctk
import numpy as np
import serial
import serial.tools.list_ports
import sounddevice as sd
from scipy.signal import butter, sosfilt

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

# Semitone offsets from the root note
SCALE_INTERVALS = {
    "Single Note Only": [0],
    "Natural Minor": [0, 2, 3, 5, 7, 8, 10],  # Root, 2nd, min3rd, 4th, 5th, min6th, min7th
    "Major": [0, 2, 4, 5, 7, 9, 11],          # Root, 2nd, maj3rd, 4th, 5th, maj6th, maj7th
    "Harmonic Minor": [0, 2, 3, 5, 7, 8, 11],
    "Minor Pentatonic": [0, 3, 5, 7, 10],
    "Major Pentatonic": [0, 2, 4, 7, 9],
}

DEGREE_NAMES = {
    0: "Root",
    2: "2nd",
    3: "Min 3rd",
    4: "Maj 3rd",
    5: "4th",
    7: "5th",
    8: "Min 6th",
    9: "Maj 6th",
    10: "Min 7th",
    11: "Maj 7th",
}


def get_scale_notes(root_name, scale_type):
    """Returns the set of note names that form the chosen scale."""
    if scale_type not in SCALE_INTERVALS:
        return [root_name]
    root_idx = NOTE_NAMES.index(root_name)
    return [(NOTE_NAMES[(root_idx + interval) % 12], interval) for interval in SCALE_INTERVALS[scale_type]]


def freq_to_note_info(freq):
    """Converts a frequency in Hz to (Note Name, Octave, Cents offset)."""
    if freq < 20:
        return "--", 0, 0
    midi_num = 69.0 + 12.0 * np.log2(freq / 440.0)
    nearest_midi = int(round(midi_num))
    cents_off = (midi_num - nearest_midi) * 100.0

    note_idx = nearest_midi % 12
    octave = (nearest_midi // 12) - 1
    return NOTE_NAMES[note_idx], octave, cents_off


def detect_pitch_autocorr(signal, sample_rate, min_freq=80, max_freq=650):
    """Calculates fundamental frequency (F0) using normalized autocorrelation."""
    min_lag = int(sample_rate / max_freq)
    max_lag = int(sample_rate / min_freq)

    corr = np.correlate(signal, signal, mode="full")
    corr = corr[len(corr) // 2 :]

    if len(corr) < max_lag:
        return 0.0, 0.0

    search_window = corr[min_lag:max_lag]
    if len(search_window) == 0:
        return 0.0, 0.0

    peak_idx = np.argmax(search_window) + min_lag
    peak_val = corr[peak_idx]
    zero_val = corr[0] + 1e-6

    periodicity = peak_val / zero_val

    # Sub-sample interpolation
    if 0 < peak_idx < len(corr) - 1:
        alpha = corr[peak_idx - 1]
        beta = corr[peak_idx]
        gamma = corr[peak_idx + 1]
        denom = 2 * (alpha - 2 * beta + gamma)
        if abs(denom) > 1e-6:
            delta = (alpha - gamma) / denom
            refined_lag = peak_idx + delta
        else:
            refined_lag = peak_idx
    else:
        refined_lag = peak_idx

    pitch_hz = sample_rate / refined_lag
    return pitch_hz, periodicity


class UnrealTCPHandler(socketserver.StreamRequestHandler):
    """Accept newline-delimited HOLD/RELEASE commands from the local UE game."""

    def handle(self):
        app = self.server.app
        app.unreal_event_queue.put("connected")
        print(f"Unreal connected from {self.client_address[0]}", flush=True)
        try:
            for raw_line in self.rfile:
                command = raw_line.decode("ascii", errors="ignore").strip().upper()
                if command in {"HOLD", "RELEASE"}:
                    app.unreal_event_queue.put(command)
                    print(f"Unreal command: {command}", flush=True)
                elif command:
                    print(f"Ignoring Unreal command: {command}", flush=True)
        except OSError as err:
            print(f"Unreal connection error: {err}", flush=True)
        finally:
            # If the game exits or its connection drops during HOLD, stop both pumps.
            app.unreal_event_queue.put("RELEASE")
            app.unreal_event_queue.put("disconnected")
            print("Unreal disconnected; queued pump stop", flush=True)


class UnrealTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False


class AudioPumpApp(ctk.CTk):
    def __init__(self):
        super().__init__()

        self.title("Acoustic Key & Scale Pump Controller")
        self.geometry("490x840")
        self.resizable(False, False)

        # Runtime state
        self.arduino = None
        self.is_connected = False
        self.pumps_active = False
        self.manual_override = False
        self.p1_manual_state = False
        self.p2_manual_state = False
        self.last_trigger_time = 0
        self.data_queue = queue.Queue()
        self.unreal_event_queue = queue.Queue()
        self.unreal_control_engaged = False
        self.unreal_armed = False
        # Microphone-driven pump activation is opt-in; UE control takes priority.
        self.mic_control_enabled = ctk.BooleanVar(value=False)
        self.unreal_server = None

        self.serial_cmd_queue = queue.Queue()
        self.serial_worker_running = True
        self.is_reconnecting = False

        self.sample_rate = 44100
        self.block_size = 2048

        # 4th-order Bandpass filter (80 Hz to 2000 Hz)
        self.sos = butter(
            N=4,
            Wn=[80.0, 2000.0],
            btype="bandpass",
            fs=self.sample_rate,
            output="sos",
        )

        # UI Setup
        self._build_connection_panel()
        self._build_pitch_hud()
        self._build_controls_panel()
        self._build_manual_panel()

        # Serial worker thread
        self.serial_thread = threading.Thread(target=self._serial_worker, daemon=True)
        self.serial_thread.start()

        self._start_unreal_server()

        # Audio
        self.stream = sd.InputStream(
            callback=self._audio_callback,
            channels=1,
            samplerate=self.sample_rate,
            blocksize=self.block_size,
        )
        self.stream.start()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_queue()

    def _start_unreal_server(self):
        try:
            self.unreal_server = UnrealTCPServer(("127.0.0.1", 8765), UnrealTCPHandler)
            self.unreal_server.app = self
            threading.Thread(
                target=self.unreal_server.serve_forever,
                kwargs={"poll_interval": 0.1},
                daemon=True,
            ).start()
            print("Unreal bridge listening on 127.0.0.1:8765", flush=True)
        except OSError as err:
            self.unreal_server = None
            print(f"Could not start Unreal bridge on 127.0.0.1:8765: {err}", flush=True)

    def _build_connection_panel(self):
        conn_frame = ctk.CTkFrame(self)
        conn_frame.pack(fill="x", padx=16, pady=(16, 6))

        ctk.CTkLabel(
            conn_frame, text="Serial Connection", font=("Arial", 12, "bold")
        ).pack(anchor="w", padx=12, pady=(8, 2))

        row = ctk.CTkFrame(conn_frame, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(0, 10))

        self.port_dropdown = ctk.CTkComboBox(
            row, values=self._get_available_ports(), width=180
        )
        self.port_dropdown.pack(side="left", padx=(0, 8))

        self.refresh_btn = ctk.CTkButton(
            row, text="↻", width=36, command=self._refresh_ports
        )
        self.refresh_btn.pack(side="left", padx=(0, 8))

        self.connect_btn = ctk.CTkButton(
            row, text="Connect", command=self._toggle_serial_connection
        )
        self.connect_btn.pack(side="right", expand=True, fill="x")

    def _build_pitch_hud(self):
        hud_frame = ctk.CTkFrame(self)
        hud_frame.pack(fill="x", padx=16, pady=6)

        # Pumps state indicator
        self.pump_badge = ctk.CTkLabel(
            hud_frame,
            text="PUMPS INACTIVE",
            font=("Arial", 18, "bold"),
            text_color="#666666",
        )
        self.pump_badge.pack(pady=(12, 4))

        # Big live note readout
        self.live_note_label = ctk.CTkLabel(
            hud_frame, text="--", font=("Arial", 54, "bold"), text_color="#38BDF8"
        )
        self.live_note_label.pack(pady=0)

        # Degree & frequency display
        self.live_degree_label = ctk.CTkLabel(
            hud_frame, text="Key Context: --", font=("Arial", 13, "bold"), text_color="#FBBF24"
        )
        self.live_degree_label.pack(pady=(0, 2))

        self.live_freq_label = ctk.CTkLabel(
            hud_frame, text="0.0 Hz (±0 cents)", font=("Arial", 12), text_color="#A0A0A0"
        )
        self.live_freq_label.pack(pady=(0, 10))

        # Audio level meter
        meter_row = ctk.CTkFrame(hud_frame, fg_color="transparent")
        meter_row.pack(fill="x", padx=16)
        ctk.CTkLabel(meter_row, text="Mic Level", font=("Arial", 11)).pack(side="left")
        self.vol_value_label = ctk.CTkLabel(
            meter_row, text="0.0000", font=("Arial", 11, "bold")
        )
        self.vol_value_label.pack(side="right")

        self.meter = ctk.CTkProgressBar(hud_frame, orientation="horizontal", height=10)
        self.meter.set(0.0)
        self.meter.pack(fill="x", padx=16, pady=(2, 14))

    def _build_controls_panel(self):
        ctrl_frame = ctk.CTkFrame(self)
        ctrl_frame.pack(fill="x", padx=16, pady=6)

        # Key & Scale Selectors
        key_frame = ctk.CTkFrame(ctrl_frame, fg_color="transparent")
        key_frame.pack(fill="x", padx=12, pady=(10, 4))

        ctk.CTkLabel(key_frame, text="Root Key:", font=("Arial", 12, "bold")).pack(
            side="left"
        )
        self.root_note_combo = ctk.CTkComboBox(
            key_frame, values=NOTE_NAMES, width=80, state="readonly", command=self._on_scale_config_change
        )
        self.root_note_combo.set("G")
        self.root_note_combo.pack(side="left", padx=(8, 16))

        ctk.CTkLabel(key_frame, text="Scale / Mode:", font=("Arial", 12, "bold")).pack(
            side="left"
        )
        self.scale_type_combo = ctk.CTkComboBox(
            key_frame,
            values=list(SCALE_INTERVALS.keys()),
            width=150,
            state="readonly",
            command=self._on_scale_config_change,
        )
        self.scale_type_combo.set("Natural Minor")  # Default: G Minor
        self.scale_type_combo.pack(side="right")

        # Label displaying acceptable scale notes
        self.scale_notes_preview = ctk.CTkLabel(
            ctrl_frame,
            text="",
            font=("Arial", 11),
            text_color="#94A3B8",
            wraplength=440,
        )
        self.scale_notes_preview.pack(fill="x", padx=12, pady=(2, 6))
        self._update_scale_preview()

        self.mic_control_checkbox = ctk.CTkCheckBox(
            ctrl_frame,
            text="Allow microphone to activate pumps",
            variable=self.mic_control_enabled,
            onvalue=True,
            offvalue=False,
            command=self._on_mic_control_toggle,
        )
        self.mic_control_checkbox.pack(anchor="w", padx=12, pady=(2, 4))

        # Volume Sensitivity Slider
        self.thresh_label = ctk.CTkLabel(
            ctrl_frame, text="Volume Sensitivity: 0.04", font=("Arial", 12)
        )
        self.thresh_label.pack(anchor="w", padx=12, pady=(6, 0))

        self.thresh_slider = ctk.CTkSlider(
            ctrl_frame,
            from_=0.01,
            to=0.25,
            number_of_steps=48,
            command=lambda v: self.thresh_label.configure(
                text=f"Volume Sensitivity: {v:.2f}"
            ),
        )
        self.thresh_slider.set(0.04)
        self.thresh_slider.pack(fill="x", padx=12, pady=(2, 6))

        # Hold Duration Slider
        self.hold_label = ctk.CTkLabel(
            ctrl_frame, text="Pump Run Duration: 0.60 s", font=("Arial", 12)
        )
        self.hold_label.pack(anchor="w", padx=12, pady=(4, 0))

        self.hold_slider = ctk.CTkSlider(
            ctrl_frame,
            from_=0.1,
            to=3.0,
            number_of_steps=29,
            command=lambda v: self.hold_label.configure(
                text=f"Pump Run Duration: {v:.2f} s"
            ),
        )
        self.hold_slider.set(0.6)
        self.hold_slider.pack(fill="x", padx=12, pady=(2, 14))

    def _build_manual_panel(self):
        manual_frame = ctk.CTkFrame(self)
        manual_frame.pack(fill="x", padx=16, pady=6)

        ctk.CTkLabel(
            manual_frame, text="Manual Override Controls", font=("Arial", 12, "bold")
        ).pack(anchor="w", padx=12, pady=(8, 4))

        btn_row = ctk.CTkFrame(manual_frame, fg_color="transparent")
        btn_row.pack(fill="x", padx=12, pady=(0, 10))

        self.manual_toggle_btn = ctk.CTkButton(
            btn_row,
            text="Turn Both ON",
            width=130,
            command=self.toggle_manual_both_pumps,
        )
        self.manual_toggle_btn.pack(side="left", padx=(0, 6), expand=True, fill="x")

        self.pump1_btn = ctk.CTkButton(
            btn_row,
            text="Pump 1: OFF",
            width=100,
            fg_color="#374151",
            hover_color="#4B5563",
            command=self.toggle_pump_1,
        )
        self.pump1_btn.pack(side="left", padx=3, expand=True, fill="x")

        self.pump2_btn = ctk.CTkButton(
            btn_row,
            text="Pump 2: OFF",
            width=100,
            fg_color="#374151",
            hover_color="#4B5563",
            command=self.toggle_pump_2,
        )
        self.pump2_btn.pack(side="left", padx=(3, 0), expand=True, fill="x")

    def toggle_manual_both_pumps(self):
        """Manually force both pumps ON or release back to automatic mode."""
        self.manual_override = not self.manual_override
        if self.manual_override:
            self._send_command(b"a")
            self.pumps_active = True
            self.p1_manual_state = True
            self.p2_manual_state = True
            self.manual_toggle_btn.configure(
                text="Turn Both OFF (Auto)",
                fg_color="#EF4444",
                hover_color="#DC2626",
            )
            self.pump1_btn.configure(text="Pump 1: ON", fg_color="#10B981")
            self.pump2_btn.configure(text="Pump 2: ON", fg_color="#10B981")
            self.pump_badge.configure(
                text="● MANUAL OVERRIDE (BOTH ON)",
                text_color="#F59E0B",
            )
        else:
            self._send_command(b"o")
            self.pumps_active = False
            self.p1_manual_state = False
            self.p2_manual_state = False
            self.manual_toggle_btn.configure(
                text="Turn Both ON",
                fg_color=["#3B8ED0", "#1F6AA5"],
                hover_color=["#36719F", "#144870"],
            )
            self.pump1_btn.configure(text="Pump 1: OFF", fg_color="#374151")
            self.pump2_btn.configure(text="Pump 2: OFF", fg_color="#374151")
            self.pump_badge.configure(text="○ PUMPS IDLE", text_color="#888888")

    def toggle_pump_1(self):
        """Toggle Pump 1 individually."""
        self.p1_manual_state = not self.p1_manual_state
        if self.p1_manual_state:
            self._send_command(b"1")
            self.pump1_btn.configure(text="Pump 1: ON", fg_color="#10B981")
        else:
            self._send_command(b"0")
            self.pump1_btn.configure(text="Pump 1: OFF", fg_color="#374151")

    def toggle_pump_2(self):
        """Toggle Pump 2 individually."""
        self.p2_manual_state = not self.p2_manual_state
        if self.p2_manual_state:
            self._send_command(b"2")
            self.pump2_btn.configure(text="Pump 2: ON", fg_color="#10B981")
        else:
            self._send_command(b"3")
            self.pump2_btn.configure(text="Pump 2: OFF", fg_color="#374151")

    def _on_scale_config_change(self, _=None):
        self._update_scale_preview()

    def _update_scale_preview(self):
        root = self.root_note_combo.get()
        scale = self.scale_type_combo.get()
        scale_notes = get_scale_notes(root, scale)
        notes_str = ", ".join([n[0] for n in scale_notes])
        self.scale_notes_preview.configure(text=f"Active Notes in {root} {scale}: [ {notes_str} ]")

    def _get_available_ports(self):
        ports = [port.device for port in serial.tools.list_ports.comports()]
        return ports if ports else ["No Ports Found"]

    def _refresh_ports(self):
        ports = self._get_available_ports()
        self.port_dropdown.configure(values=ports)
        if ports and ports[0] != "No Ports Found":
            self.port_dropdown.set(ports[0])

    def _toggle_serial_connection(self):
        if not self.is_connected:
            selected_port = self.port_dropdown.get()
            if not selected_port or selected_port == "No Ports Found":
                return
            try:
                self.arduino = serial.Serial(selected_port, 9600, timeout=1)
                time.sleep(1.5)
                self.is_connected = True
                self.connect_btn.configure(
                    text="Disconnect", fg_color="#B22222", hover_color="#8B0000"
                )
                self.port_dropdown.configure(state="disabled")
            except Exception as err:
                print(f"Connection failed: {err}")
        else:
            self._disconnect_serial()

    def _send_command(self, cmd: bytes):
        self.serial_cmd_queue.put(cmd)

    def _on_mic_control_toggle(self):
        if self.unreal_control_engaged:
            self.mic_control_enabled.set(False)
            self.mic_control_checkbox.configure(state="disabled")
            return
        if not self.mic_control_enabled.get() and self.pumps_active:
            self._send_command(b"o")
            self.pumps_active = False
            self.pump_badge.configure(text="○ PUMPS IDLE", text_color="#888888")

    def _process_unreal_events(self):
        while True:
            try:
                event = self.unreal_event_queue.get_nowait()
            except queue.Empty:
                return

            if event == "connected":
                self.unreal_control_engaged = True
                self.unreal_armed = False
                self.mic_control_enabled.set(False)
                self.mic_control_checkbox.configure(state="disabled")
                self.manual_override = False
                self.p1_manual_state = False
                self.p2_manual_state = False
                if self.is_connected:
                    self._send_command(b"o")
                self.pumps_active = False
                for button in (
                    self.manual_toggle_btn,
                    self.pump1_btn,
                    self.pump2_btn,
                    self.mic_control_checkbox,
                ):
                    button.configure(state="disabled")
                self.pump_badge.configure(
                    text="UNREAL CONNECTED (MIC CONTROL PAUSED)", text_color="#38BDF8"
                )

            elif event == "HOLD":
                # E is an arm/enable signal. The microphone's existing pitch and
                # volume checks decide when the pumps actually turn on.
                self.unreal_armed = True
                if self.is_connected:
                    self.pump_badge.configure(
                        text="ARMED — WAITING FOR IN-KEY SOUND", text_color="#38BDF8"
                    )
                else:
                    self.pump_badge.configure(
                        text="ARMED — ARDUINO NOT CONNECTED", text_color="#F59E0B"
                    )

            elif event == "RELEASE":
                self.unreal_armed = False
                if self.is_connected:
                    self._send_command(b"o")
                self.pumps_active = False
                self.p1_manual_state = False
                self.p2_manual_state = False
                if self.unreal_control_engaged:
                    self.pump_badge.configure(
                        text="UNREAL CONNECTED (DISARMED)", text_color="#38BDF8"
                    )
                else:
                    self.pump_badge.configure(
                        text="○ PUMPS IDLE", text_color="#888888"
                    )

            elif event == "disconnected":
                self.unreal_control_engaged = False
                self.unreal_armed = False
                if self.is_connected:
                    self._send_command(b"o")
                self.pumps_active = False
                for button in (
                    self.manual_toggle_btn,
                    self.pump1_btn,
                    self.pump2_btn,
                    self.mic_control_checkbox,
                ):
                    button.configure(state="normal")
                self.pump_badge.configure(
                    text="UNREAL DISCONNECTED (MIC CONTROL OFF)",
                    text_color="#A0A0A0",
                )

    def _serial_worker(self):
        while self.serial_worker_running:
            try:
                cmd = self.serial_cmd_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            if self.arduino and self.is_connected:
                try:
                    self.arduino.write(cmd)
                    self.arduino.flush()
                except (serial.SerialException, OSError):
                    self.after(0, self._handle_serial_drop)

    def _handle_serial_drop(self):
        if self.is_reconnecting:
            return
        self.is_reconnecting = True
        self._disconnect_serial()
        threading.Thread(target=self._auto_reconnect_worker, daemon=True).start()

    def _auto_reconnect_worker(self):
        selected_port = self.port_dropdown.get()
        for _ in range(5):
            time.sleep(1.0)
            try:
                available = [p.device for p in serial.tools.list_ports.comports()]
                if selected_port in available:
                    ser = serial.Serial(selected_port, 9600, timeout=1)
                    time.sleep(1.5)
                    self.arduino = ser
                    self.is_connected = True

                    def _restore():
                        self.connect_btn.configure(
                            text="Disconnect",
                            fg_color="#B22222",
                            hover_color="#8B0000",
                        )
                        self.port_dropdown.configure(state="disabled")

                    self.after(0, _restore)
                    self.is_reconnecting = False
                    return
            except Exception:
                pass
        self.is_reconnecting = False

    def _disconnect_serial(self):
        if self.arduino:
            try:
                if self.arduino.is_open:
                    self.arduino.write(b"o")  # Shuts off both pumps
                    self.arduino.flush()
                    self.arduino.close()
            except Exception:
                pass

        self.arduino = None
        self.is_connected = False
        self.pumps_active = False
        self.manual_override = False
        self.p1_manual_state = False
        self.p2_manual_state = False

        self.connect_btn.configure(
            text="Connect",
            fg_color=["#3B8ED0", "#1F6AA5"],
            hover_color=["#36719F", "#144870"],
        )
        self.port_dropdown.configure(state="normal")
        self.pump_badge.configure(text="PUMPS INACTIVE", text_color="#666666")
        self.manual_toggle_btn.configure(
            text="Turn Both ON",
            fg_color=["#3B8ED0", "#1F6AA5"],
            hover_color=["#36719F", "#144870"],
        )
        self.pump1_btn.configure(text="Pump 1: OFF", fg_color="#374151")
        self.pump2_btn.configure(text="Pump 2: OFF", fg_color="#374151")

    def _audio_callback(self, indata, frames, time_info, status):
        raw = indata[:, 0]
        rms = float(np.sqrt(np.mean(raw**2)))

        filtered = sosfilt(self.sos, raw)
        pitch_hz, periodicity = 0.0, 0.0

        if rms > 0.015:
            pitch_hz, periodicity = detect_pitch_autocorr(filtered, self.sample_rate)

        note_name, octave, cents = "--", 0, 0
        if periodicity > 0.40 and 65.0 < pitch_hz < 800.0:
            note_name, octave, cents = freq_to_note_info(pitch_hz)

        self.data_queue.put((rms, pitch_hz, note_name, octave, cents))

    def _poll_queue(self):
        self._process_unreal_events()

        latest = None
        try:
            while True:
                latest = self.data_queue.get_nowait()
        except queue.Empty:
            pass

        if latest is not None:
            rms, pitch_hz, note_name, octave, cents = latest

            # Update live meters
            self.meter.set(min(rms * 4.0, 1.0))
            self.vol_value_label.configure(text=f"{rms:.4f}")

            # Resolve key/scale context
            root_key = self.root_note_combo.get()
            scale_type = self.scale_type_combo.get()
            scale_notes_data = get_scale_notes(root_key, scale_type)
            scale_note_names = [item[0] for item in scale_notes_data]

            is_in_key = False
            role_text = "Out of Key"
            role_color = "#EF4444"

            if note_name != "--":
                display_str = f"{note_name}{octave}"
                self.live_note_label.configure(text=display_str)
                self.live_freq_label.configure(
                    text=f"{pitch_hz:.1f} Hz ({cents:+.0f} cents)"
                )

                if note_name in scale_note_names:
                    is_in_key = True
                    interval = next(item[1] for item in scale_notes_data if item[0] == note_name)
                    role = DEGREE_NAMES.get(interval, f"+{interval} semitones")
                    role_text = f"In {root_key} {scale_type}: {role}"
                    role_color = "#10B981"
                else:
                    role_text = f"NotInKey ({root_key} {scale_type})"

                self.live_degree_label.configure(text=role_text, text_color=role_color)
            else:
                self.live_note_label.configure(text="--")
                self.live_freq_label.configure(text="Listening...")
                self.live_degree_label.configure(text="Key Context: --", text_color="#A0A0A0")

            # Check pump activation (skipped if manual override is engaged)
            mic_trigger_allowed = (
                self.unreal_control_engaged and self.unreal_armed
            ) or (
                not self.unreal_control_engaged and self.mic_control_enabled.get()
            )
            if mic_trigger_allowed and not self.manual_override:
                now = time.time()
                threshold = self.thresh_slider.get()
                hold_duration = self.hold_slider.get()

                should_activate = (
                    (rms > threshold)
                    and is_in_key
                    and (abs(cents) <= 45.0)
                )

                if should_activate:
                    self.last_trigger_time = now
                    if not self.is_connected:
                        if self.unreal_control_engaged and self.unreal_armed:
                            self.pump_badge.configure(
                                text="SOUND DETECTED — ARDUINO NOT CONNECTED",
                                text_color="#F59E0B",
                            )
                    elif not self.pumps_active:
                        self._send_command(b"a")  # Turns ON both pumps
                        self.pumps_active = True
                        self.pump_badge.configure(
                            text=f"● BOTH PUMPS ACTIVE ({note_name} in {root_key} {scale_type})",
                            text_color="#00E676",
                        )
                else:
                    if self.pumps_active and (now - self.last_trigger_time > hold_duration):
                        self._send_command(b"o")  # Turns OFF both pumps
                        self.pumps_active = False
                        self.pump_badge.configure(
                            text="○ PUMPS IDLE", text_color="#888888"
                        )
                    elif (
                        self.unreal_control_engaged
                        and self.unreal_armed
                        and not self.is_connected
                    ):
                        self.pump_badge.configure(
                            text="ARMED — ARDUINO NOT CONNECTED", text_color="#F59E0B"
                        )

        self.after(20, self._poll_queue)

    def _on_close(self):
        self.serial_worker_running = False
        if self.unreal_server:
            try:
                self.unreal_server.shutdown()
                self.unreal_server.server_close()
            except OSError:
                pass
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:
            pass
        self._disconnect_serial()
        self.destroy()


if __name__ == "__main__":
    app = AudioPumpApp()
    app.mainloop()
