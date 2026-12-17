"""Fruit Slash: a Fruit Ninja-style game swung with an ESP32 and MPU6050.

Upload esp32-Fruit-Slash-MPU6050.ino, close the Serial Monitor, then from
this folder:

    py -m pip install -r requirements.txt
    py fruit_ninja.py

Hold the ESP32 flat, USB jack toward you, and swing it like a knife.
Twist for left/right cuts and nod for up/down cuts. Press 1, 2, or 3 if
the blade moves the wrong way. Drag the mouse when the board is unplugged.
"""

from __future__ import annotations

import argparse
from array import array
from dataclasses import dataclass
import math
import os
import random
import time

import pygame

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = None
    list_ports = None


WIDTH, HEIGHT = 1100, 720
FPS = 60
GRAVITY = 1550.0
TRAIL_LIFE = 0.22
SLASH_RATE = 130.0  # deg/s below this is hand jitter, not a cut
PX_PER_DEG = 32.0

# (name, gyro index for horizontal, gyro index for vertical) into (gx, gy, gz)
PRESETS = (
    ("A  flat twist", 2, 0),
    ("B  upright", 1, 0),
    ("C  side chop", 2, 1),
)

RADIUS = {
    "apple": 32,
    "orange": 30,
    "banana": 36,
    "coconut": 33,
    "watermelon": 46,
    "golden": 28,
    "bomb": 31,
}
SCORES = {
    "apple": 10,
    "orange": 10,
    "banana": 20,
    "coconut": 20,
    "watermelon": 30,
    "golden": 50,
}
JUICE = {
    "apple": (214, 48, 42),
    "orange": (242, 140, 28),
    "banana": (242, 206, 64),
    "coconut": (236, 228, 210),
    "watermelon": (214, 42, 58),
    "golden": (255, 214, 80),
    "bomb": (255, 140, 40),
}
BANNERS = {2: "NICE", 3: "SWEET", 4: "JUICY", 5: "FRENZY"}

WHITE = (255, 250, 240)
GOLD = (255, 214, 90)
CREAM = (255, 244, 220)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def lerp_color(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return tuple(int(lerp(a[i], b[i], t)) for i in range(3))  # type: ignore[return-value]


def point_segment_distance(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx = x2 - x1
    dy = y2 - y1
    length_sq = dx * dx + dy * dy
    if length_sq < 1e-6:
        return math.hypot(px - x1, py - y1)
    t = clamp(((px - x1) * dx + (py - y1) * dy) / length_sq, 0.0, 1.0)
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def map_rates(gx: float, gy: float, gz: float, preset: int, sign_x: float, sign_y: float) -> tuple[float, float]:
    rates = (gx, gy, gz)
    name_ignored, horizontal, vertical = PRESETS[preset % len(PRESETS)]
    del name_ignored
    return rates[horizontal] * sign_x, rates[vertical] * sign_y


def parse_slash(line: str) -> tuple[float, float, float, float, float] | None:
    parts = line.strip().split(",")
    if len(parts) != 6 or parts[0] != "SLASH":
        return None
    try:
        roll, pitch, gx, gy, gz = (float(part) for part in parts[1:])
    except ValueError:
        return None
    values = (roll, pitch, gx, gy, gz)
    if not all(math.isfinite(value) for value in values):
        return None
    return (
        clamp(roll, -180, 180),
        clamp(pitch, -90, 90),
        clamp(gx, -2000, 2000),
        clamp(gy, -2000, 2000),
        clamp(gz, -2000, 2000),
    )


def _strong(cuts: list[tuple[float, float, float, float]]) -> bool:
    return any(math.hypot(x2 - x1, y2 - y1) >= 70 for x1, y1, x2, y2 in cuts)


@dataclass
class Fruit:
    kind: str
    x: float
    y: float
    vx: float
    vy: float
    r: float
    rot: float = 0.0
    spin: float = 0.0
    alive: bool = True


@dataclass
class Piece:
    kind: str
    sign: int
    x: float
    y: float
    vx: float
    vy: float
    rot: float
    spin: float
    life: float


@dataclass
class Particle:
    x: float
    y: float
    vx: float
    vy: float
    life: float
    max_life: float
    color: tuple[int, int, int]
    radius: float


@dataclass
class Popup:
    x: float
    y: float
    text: str
    life: float = 0.7
    max_life: float = 0.7


class Match:
    """Fruit volleys, slices, and lives. Drawing and the serial port stay outside."""

    def __init__(self, rng: random.Random | None = None) -> None:
        self.rng = rng or random.Random()
        self.best = 0
        self._fresh()

    def _fresh(self) -> None:
        self.status = "ready"
        self.score = 0
        self.lives = 3
        self.combo = 0
        self.best_combo = 0
        self.since_slice = 1.0
        self.spawn_timer = 1.15
        self.elapsed = 0.0
        self.cooldown = 0.0
        self.paused = False
        self.request_start = False
        self.reason = ""
        self.banner = ""
        self.banner_life = 0.0
        self.shake = 0.0
        self.flash_rgb = (255, 255, 255)
        self.flash_a = 0.0
        self.fruits: list[Fruit] = []
        self.pieces: list[Piece] = []
        self.particles: list[Particle] = []
        self.popups: list[Popup] = []
        self.events: list[str] = []

    def start(self) -> None:
        best = self.best
        self._fresh()
        self.best = best
        self.status = "playing"
        self.spawn("apple", WIDTH * 0.34, 400)
        self.spawn("orange", WIDTH * 0.50, 360)
        self.spawn("watermelon", WIDTH * 0.67, 430)
        self.events.append("start")

    def update(self, dt: float, cuts: list[tuple[float, float, float, float]]) -> None:
        self.events.clear()
        self.elapsed += dt
        self.since_slice += dt
        if self.since_slice > 0.48:
            self.combo = 0
        self.banner_life = max(0.0, self.banner_life - dt)
        self.flash_a = max(0.0, self.flash_a - dt * 320)
        self.shake = max(0.0, self.shake - dt * 30)
        wants = self.request_start or _strong(cuts)
        self.request_start = False

        if self.status == "ready":
            if not wants:
                self._fx(dt)
                return
            self.start()

        if self.status == "over":
            self.cooldown -= dt
            self._physics(dt, count_miss=False)
            self._fx(dt)
            if self.cooldown <= 0 and wants:
                self.start()
            return

        if self.paused:
            return

        self._slice(cuts)
        self._physics(dt, count_miss=True)
        self._spawn(dt)
        self._fx(dt)

    def spawn(self, kind: str | None = None, x: float | None = None, apex: float | None = None) -> None:
        if kind is None:
            kind = self._pick_kind()
        radius = RADIUS[kind]
        if x is None:
            x = self.rng.uniform(150, WIDTH - 150)
        y = HEIGHT + radius + 8
        pace = clamp(self.score / 280.0, 0.0, 1.0)
        if apex is None:
            apex = self.rng.uniform(lerp(320, 160, pace), lerp(470, 420, pace))
        apex = clamp(apex, 120, HEIGHT - 180)
        rise = max(40.0, y - apex)
        gravity = self._flight_gravity()
        vy = -math.sqrt(2 * gravity * rise) * self.rng.uniform(0.97, 1.04)
        drift = 0.45 + 0.55 * (gravity / GRAVITY)
        vx = ((WIDTH / 2 - x) * self.rng.uniform(0.08, 0.2) + self.rng.uniform(-50, 50)) * drift
        spin = self.rng.uniform(-50, 50) * drift
        if kind == "bomb":
            spin = self.rng.uniform(-25, 25)
        self.fruits.append(Fruit(kind, x, y, vx, vy, radius, self.rng.uniform(0, 360), spin))

    def _flight_gravity(self) -> float:
        pace = clamp(self.score / 280.0, 0.0, 1.0)
        return lerp(520.0, GRAVITY, pace)

    def _pick_kind(self) -> str:
        bomb_on_screen = any(fruit.kind == "bomb" and fruit.alive for fruit in self.fruits)
        if self.score >= 80 and self.rng.random() < 0.055:
            return "golden"
        bomb_chance = 0.0 if self.score < 30 else min(0.2, 0.07 + self.score / 900)
        if not bomb_on_screen and self.rng.random() < bomb_chance:
            return "bomb"
        return self.rng.choice(["apple", "apple", "orange", "orange", "banana", "watermelon", "coconut"])

    def _slice(self, cuts: list[tuple[float, float, float, float]]) -> None:
        hit_bomb = False
        for x1, y1, x2, y2 in cuts:
            for fruit in self.fruits:
                if not fruit.alive or fruit.y > HEIGHT - 8:
                    continue
                pad = 0 if fruit.kind == "bomb" else 10
                if point_segment_distance(fruit.x, fruit.y, x1, y1, x2, y2) > fruit.r + pad:
                    continue
                if fruit.kind == "bomb":
                    hit_bomb = True
                    self._explode(fruit)
                else:
                    self._cut_fruit(fruit, x1, y1, x2, y2)
        if hit_bomb:
            self._over("You sliced a bomb", "bomb")

    def _cut_fruit(self, fruit: Fruit, x1: float, y1: float, x2: float, y2: float) -> None:
        fruit.alive = False
        self.combo += 1
        self.since_slice = 0.0
        self.best_combo = max(self.best_combo, self.combo)
        gained = SCORES[fruit.kind] * self.combo
        self.score += gained
        self.best = max(self.best, self.score)
        dx = x2 - x1
        dy = y2 - y1
        length = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / length, dx / length
        align = math.degrees(math.atan2(dy, dx)) - 90.0
        for sign in (-1, 1):
            self.pieces.append(
                Piece(
                    fruit.kind,
                    sign,
                    fruit.x + nx * 8 * sign,
                    fruit.y + ny * 8 * sign,
                    fruit.vx + nx * 280 * sign,
                    fruit.vy + ny * 280 * sign - 40,
                    align,
                    170 * sign,
                    0.9,
                )
            )
        self._burst(fruit.x, fruit.y, JUICE[fruit.kind], 16, 360)
        self._burst(fruit.x, fruit.y, (255, 255, 255), 5, 180)
        self.popups.append(Popup(fruit.x, fruit.y - 12, f"+{gained}"))
        self.flash_rgb = (255, 255, 255)
        self.flash_a = max(self.flash_a, 36)
        sound = "gold" if fruit.kind == "golden" else ("slice", "slice2", "slice3")[min(2, self.combo - 1)]
        self.events.append(sound)
        if self.combo >= 2:
            self.banner = BANNERS.get(self.combo, "FRENZY")
            self.banner_life = 0.55
            self.shake = max(self.shake, 4.0 if self.combo < 4 else 7.0)

    def _explode(self, fruit: Fruit) -> None:
        fruit.alive = False
        self.shake = 16
        self.flash_rgb = (255, 120, 40)
        self.flash_a = 140
        self._burst(fruit.x, fruit.y, (255, 150, 40), 26, 460)
        self._burst(fruit.x, fruit.y, (70, 70, 70), 14, 280)

    def _physics(self, dt: float, count_miss: bool) -> None:
        for fruit in self.fruits:
            if not fruit.alive:
                continue
            fruit.vy += self._flight_gravity() * dt
            fruit.x += fruit.vx * dt
            fruit.y += fruit.vy * dt
            fruit.rot += fruit.spin * dt
            if fruit.y < HEIGHT:
                if fruit.x < fruit.r:
                    fruit.x = fruit.r
                    fruit.vx = abs(fruit.vx) * 0.65
                elif fruit.x > WIDTH - fruit.r:
                    fruit.x = WIDTH - fruit.r
                    fruit.vx = -abs(fruit.vx) * 0.65
            if fruit.y - fruit.r > HEIGHT and fruit.vy > 0:
                fruit.alive = False
                if count_miss and fruit.kind != "bomb" and self.status == "playing":
                    self._miss(fruit.x)
        self.fruits = [fruit for fruit in self.fruits if fruit.alive]

    def _miss(self, x: float) -> None:
        self.combo = 0
        self.shake = max(self.shake, 6)
        self.flash_rgb = (255, 60, 50)
        self.flash_a = 100
        self._burst(x, HEIGHT - 24, (120, 86, 42), 10, 180)
        if self.lives <= 1:
            self.lives = 0
            self._over("Too much fruit hit the grass", "over")
            return
        self.lives -= 1
        self.events.append("miss")

    def _over(self, reason: str, sound: str) -> None:
        if self.status != "playing":
            return
        self.status = "over"
        self.reason = reason
        self.cooldown = 1.05
        self.paused = False
        self.best = max(self.best, self.score)
        self.events.append(sound)

    def _spawn(self, dt: float) -> None:
        self.spawn_timer -= dt
        alive = len(self.fruits)
        if self.spawn_timer > 0 or alive >= 6:
            return
        self.spawn_timer = max(0.46, 1.55 - self.score / 220.0)
        self.spawn()
        if self.score > 40 and alive < 5 and self.rng.random() < 0.34:
            self.spawn()

    def _burst(self, x: float, y: float, color: tuple[int, int, int], count: int, speed: float) -> None:
        for _ in range(count):
            angle = self.rng.random() * math.tau
            spd = self.rng.uniform(speed * 0.2, speed)
            life = self.rng.uniform(0.22, 0.55)
            self.particles.append(
                Particle(
                    x,
                    y,
                    math.cos(angle) * spd,
                    math.sin(angle) * spd - 70,
                    life,
                    life,
                    color,
                    self.rng.uniform(2.0, 5.2),
                )
            )
        if len(self.particles) > 240:
            del self.particles[: len(self.particles) - 240]

    def _fx(self, dt: float) -> None:
        kept_pieces: list[Piece] = []
        for piece in self.pieces:
            piece.life -= dt
            piece.vy += self._flight_gravity() * dt
            piece.x += piece.vx * dt
            piece.y += piece.vy * dt
            piece.rot += piece.spin * dt
            if piece.life > 0 and piece.y < HEIGHT + 140:
                kept_pieces.append(piece)
        self.pieces = kept_pieces

        kept_parts: list[Particle] = []
        for particle in self.particles:
            particle.life -= dt
            particle.vy += 700 * dt
            particle.x += particle.vx * dt
            particle.y += particle.vy * dt
            if particle.life > 0:
                kept_parts.append(particle)
        self.particles = kept_parts

        kept_popups: list[Popup] = []
        for popup in self.popups:
            popup.life -= dt
            popup.y -= 42 * dt
            if popup.life > 0:
                kept_popups.append(popup)
        self.popups = kept_popups


class Blade:
    """Turns gyro samples or mouse drags into slash segments."""

    def __init__(self) -> None:
        self.x = WIDTH / 2
        self.y = HEIGHT * 0.48
        self.trail: list[tuple[float, float, float]] = []
        self.preset = 0
        self.sign_x = -1.0
        self.sign_y = -1.0
        self.gain = PX_PER_DEG
        self.pointer_fresh = True
        self.bias = [0.0, 0.0, 0.0]
        self.help_timer = 8.0

    def home(self) -> None:
        self.x = WIDTH / 2
        self.y = HEIGHT * 0.48
        self.pointer_fresh = True
        self.bias = [0.0, 0.0, 0.0]

    def step(self, gx: float, gy: float, gz: float, dt: float) -> tuple[float, float, float, float] | None:
        speed = math.hypot(gx, gy, gz)
        if speed < 40.0:
            blend = min(1.0, dt / 1.2)
            self.bias[0] += blend * (gx - self.bias[0])
            self.bias[1] += blend * (gy - self.bias[1])
            self.bias[2] += blend * (gz - self.bias[2])
        rate_x, rate_y = map_rates(
            gx - self.bias[0],
            gy - self.bias[1],
            gz - self.bias[2],
            self.preset,
            self.sign_x,
            self.sign_y,
        )
        rate = math.hypot(rate_x, rate_y)
        if rate < SLASH_RATE:
            return None
        boost = clamp(1.0 + (rate - 140.0) / 340.0, 1.0, 2.8)
        dx = rate_x * self.gain * boost * dt
        dy = rate_y * self.gain * boost * dt
        if math.hypot(dx, dy) < 20.0:
            return None
        x1, y1 = self.x, self.y
        x2 = x1 + dx
        y2 = y1 + dy
        self.x = clamp(x2, 12, WIDTH - 12)
        self.y = clamp(y2, 12, HEIGHT - 12)
        self._push(x1, y1, x2, y2)
        return (x1, y1, x2, y2)

    def follow_pointer(self, x: float, y: float) -> tuple[float, float, float, float] | None:
        if self.pointer_fresh:
            self.pointer_fresh = False
            self.x, self.y = x, y
            return None
        px, py = self.x, self.y
        self.x, self.y = x, y
        if math.hypot(x - px, y - py) < 14:
            return None
        self._push(px, py, x, y)
        return (px, py, x, y)

    def coast(self, dt: float) -> None:
        if self.trail:
            return
        self.x += (WIDTH / 2 - self.x) * min(1.0, 2.4 * dt)
        self.y += (HEIGHT * 0.48 - self.y) * min(1.0, 2.4 * dt)

    def age(self, dt: float) -> None:
        self.help_timer = max(0.0, self.help_timer - dt)
        self.trail = [(x, y, life - dt) for x, y, life in self.trail if life - dt > 0]

    def nudge_help(self) -> None:
        self.help_timer = 3.0

    def _push(self, x1: float, y1: float, x2: float, y2: float) -> None:
        if not self.trail or math.hypot(self.trail[-1][0] - x1, self.trail[-1][1] - y1) > 36:
            self.trail.append((x1, y1, TRAIL_LIFE))
        self.trail.append((x2, y2, TRAIL_LIFE))
        if len(self.trail) > 48:
            del self.trail[: len(self.trail) - 48]


class BladeLink:
    """Nonblocking reader for SLASH packets. The game stays playable on the mouse."""

    def __init__(self, port: str | None) -> None:
        self.requested_port = port
        self.connection = None
        self.port_name = ""
        self.buffer = bytearray()
        self.samples: list[tuple[float, float, float]] = []
        self.mag = 0.0
        self.last_packet = 0.0
        self.next_connect = 0.0
        self.centered = False
        self.other_firmware = False
        self.message = "Searching for ESP32"

    def _ports(self) -> list[str]:
        if self.requested_port:
            return [self.requested_port]
        if list_ports is None:
            return []
        available = list(list_ports.comports())
        preferred = [port for port in available if port.vid in (0x303A, 0x10C4, 0x1A86, 0x0403)]
        return [port.device for port in preferred or available]

    def update(self) -> None:
        now = time.monotonic()
        self.samples.clear()
        self.centered = False
        if self.connection is None:
            if now < self.next_connect or serial is None:
                if serial is None:
                    self.message = "pyserial is not installed — mouse swing is on"
                return
            self.next_connect = now + 3.0
            for port in self._ports():
                try:
                    # Default DTR/RTS levels hold an ESP32 DevKit in reset, so the
                    # sketch never runs. Release both lines, then pulse reset.
                    connection = serial.Serial()
                    connection.port = port
                    connection.baudrate = 115200
                    connection.timeout = 0
                    connection.write_timeout = 0
                    connection.dtr = False
                    connection.rts = False
                    connection.open()
                    connection.rts = True
                    time.sleep(0.05)
                    connection.rts = False
                    connection.dtr = False
                    time.sleep(0.2)
                    connection.reset_input_buffer()
                    self.connection = connection
                    self.port_name = port
                    self.buffer.clear()
                    self.message = f"Connecting to {port}"
                    break
                except (OSError, serial.SerialException):
                    continue
            if self.connection is None:
                self.message = "No ESP32 connected — drag the mouse to slice"
            return

        try:
            waiting = self.connection.in_waiting
            if waiting:
                self.buffer.extend(self.connection.read(min(waiting, 4096)))
                if len(self.buffer) > 8192:
                    self.buffer = self.buffer[-2048:]
                while b"\n" in self.buffer:
                    raw, _, rest = self.buffer.partition(b"\n")
                    self.buffer = bytearray(rest)
                    line = raw.decode("ascii", errors="ignore")
                    sample = parse_slash(line)
                    if sample is not None:
                        _roll, _pitch, gx, gy, gz = sample
                        self.samples.append((gx, gy, gz))
                        self.mag = math.hypot(gx, gy, gz)
                        self.last_packet = now
                        self.other_firmware = False
                        self.message = f"MPU6050 live on {self.port_name}"
                    elif line.strip() == "CENTERED":
                        self.centered = True
                        self.last_packet = now
                    elif line.startswith("ERROR"):
                        self.message = line.strip()
                    elif line.startswith(("IMU,", "MOTION,", "READY,")):
                        if line.startswith(("IMU,", "MOTION,")):
                            self.other_firmware = True
                            self.message = "Upload esp32-Fruit-Slash-MPU6050.ino for swings"
                        self.last_packet = now
            if len(self.samples) > 8:
                self.samples = self.samples[-8:]
            if self.last_packet and now - self.last_packet > 1.0 and not self.message.startswith("ERROR"):
                self.mag = 0.0
                self.message = f"Waiting for MPU6050 on {self.port_name}"
        except (OSError, serial.SerialException):
            self.close()
            self.message = "ESP32 disconnected — drag the mouse to slice"
            self.next_connect = now + 2.0

    @property
    def live(self) -> bool:
        return (
            self.connection is not None
            and not self.other_firmware
            and time.monotonic() - self.last_packet < 0.45
        )

    def center(self) -> None:
        if self.connection is None:
            return
        try:
            self.connection.write(b"C")
        except (OSError, serial.SerialException):
            self.close()

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        self.last_packet = 0.0
        self.samples.clear()
        self.mag = 0.0


def _disc(radius: int, rim: tuple[int, int, int], fill: tuple[int, int, int]) -> pygame.Surface:
    pad = 18
    size = radius * 2 + pad * 2
    surf = pygame.Surface((size, size), pygame.SRCALPHA)
    center = size // 2
    pygame.draw.circle(surf, rim, (center, center), radius)
    pygame.draw.circle(surf, fill, (center, center), max(1, radius - 5))
    shine = (center - radius // 3, center - radius // 3)
    pygame.draw.circle(surf, (255, 255, 255, 78), shine, max(3, radius // 6))
    return surf


def _split(disc: pygame.Surface) -> tuple[pygame.Surface, pygame.Surface]:
    left = disc.copy()
    right = disc.copy()
    width, height = disc.get_size()
    left.fill((0, 0, 0, 0), pygame.Rect(width // 2, 0, width - width // 2, height))
    right.fill((0, 0, 0, 0), pygame.Rect(0, 0, width // 2, height))
    pygame.draw.line(left, (255, 255, 255, 150), (width // 2 - 1, 16), (width // 2 - 1, height - 16), 2)
    pygame.draw.line(right, (255, 255, 255, 150), (width // 2, 16), (width // 2, height - 16), 2)
    return left, right


def _star(surf: pygame.Surface, x: int, y: int, radius: int, color: tuple[int, int, int]) -> None:
    points = []
    for index in range(10):
        angle = -math.pi / 2 + index * math.pi / 5
        arm = radius if index % 2 == 0 else radius * 0.45
        points.append((x + math.cos(angle) * arm, y + math.sin(angle) * arm))
    pygame.draw.polygon(surf, color, points)


class Sprites:
    def __init__(self) -> None:
        self.whole: dict[str, pygame.Surface] = {}
        self.half: dict[str, tuple[pygame.Surface, pygame.Surface]] = {}
        self._build()

    def _build(self) -> None:
        apple = _disc(RADIUS["apple"], (128, 24, 28), (214, 42, 46))
        center = apple.get_width() // 2
        radius = RADIUS["apple"]
        pygame.draw.line(apple, (92, 56, 28), (center, center - radius + 4), (center, center - radius - 10), 3)
        pygame.draw.ellipse(apple, (46, 150, 62), (center + 1, center - radius - 16, 16, 9))
        self.whole["apple"] = apple
        flesh = _disc(radius, (150, 36, 40), (236, 214, 150))
        pygame.draw.circle(flesh, (92, 48, 28), (center - 6, center), 3)
        pygame.draw.circle(flesh, (92, 48, 28), (center + 5, center + 2), 3)
        self.half["apple"] = _split(flesh)

        orange = _disc(RADIUS["orange"], (176, 78, 12), (242, 140, 28))
        c = orange.get_width() // 2
        for dx, dy in ((-8, -4), (7, -2), (-3, 8), (6, 7), (0, -9)):
            pygame.draw.circle(orange, (214, 110, 18), (c + dx, c + dy), 2)
        pygame.draw.ellipse(orange, (46, 140, 52), (c - 3, c - RADIUS["orange"] - 8, 12, 8))
        self.whole["orange"] = orange
        orange_flesh = _disc(RADIUS["orange"], (186, 96, 16), (255, 186, 90))
        for index in range(6):
            angle = index * math.pi / 3
            pygame.draw.line(
                orange_flesh,
                (230, 140, 40),
                (c, c),
                (c + math.cos(angle) * (RADIUS["orange"] - 8), c + math.sin(angle) * (RADIUS["orange"] - 8)),
                2,
            )
        self.half["orange"] = _split(orange_flesh)

        coconut = _disc(RADIUS["coconut"], (78, 48, 28), (132, 88, 52))
        c = coconut.get_width() // 2
        for dx, dy in ((-7, 0), (7, 0), (0, 8)):
            pygame.draw.circle(coconut, (58, 34, 20), (c + dx, c + dy), 4)
        self.whole["coconut"] = coconut
        self.half["coconut"] = _split(_disc(RADIUS["coconut"], (92, 60, 32), (240, 232, 214)))

        melon = pygame.Surface((RADIUS["watermelon"] * 2 + 36, RADIUS["watermelon"] * 2 + 36), pygame.SRCALPHA)
        c = melon.get_width() // 2
        r = RADIUS["watermelon"]
        pygame.draw.circle(melon, (22, 110, 48), (c, c), r)
        pygame.draw.circle(melon, (58, 168, 72), (c, c), r - 4)
        for ox in (-18, -6, 6, 18):
            pygame.draw.ellipse(melon, (18, 96, 42), (c + ox - 4, c - r + 10, 9, 2 * r - 20))
        pygame.draw.circle(melon, (16, 78, 36), (c, c), r, 3)
        pygame.draw.circle(melon, (220, 255, 220, 70), (c - r // 3, c - r // 3), r // 6)
        self.whole["watermelon"] = melon
        flesh = _disc(r, (28, 120, 52), (214, 48, 62))
        fc = flesh.get_width() // 2
        for dx, dy in ((-10, -4), (8, 2), (-2, 12), (12, -10), (0, -8)):
            pygame.draw.ellipse(flesh, (42, 18, 22), (fc + dx, fc + dy, 6, 8))
        pygame.draw.circle(flesh, (46, 150, 64), (fc, fc), r - 7, 5)
        self.half["watermelon"] = _split(flesh)

        golden = _disc(RADIUS["golden"], (186, 120, 20), (255, 206, 64))
        _star(golden, golden.get_width() // 2, golden.get_height() // 2, 12, (255, 248, 210))
        self.whole["golden"] = golden
        self.half["golden"] = _split(_disc(RADIUS["golden"], (186, 120, 20), (255, 236, 170)))

        banana = pygame.Surface((120, 78), pygame.SRCALPHA)
        pygame.draw.arc(banana, (236, 196, 48), (6, 6, 108, 86), 0.35, 2.75, 16)
        pygame.draw.arc(banana, (250, 230, 120), (10, 12, 96, 70), 0.55, 2.4, 7)
        pygame.draw.circle(banana, (96, 64, 24), (22, 58), 5)
        pygame.draw.circle(banana, (82, 54, 22), (102, 20), 4)
        self.whole["banana"] = banana
        self.half["banana"] = _split(banana)

        bomb = _disc(RADIUS["bomb"], (20, 20, 22), (42, 44, 48))
        c = bomb.get_width() // 2
        r = RADIUS["bomb"]
        pygame.draw.circle(bomb, (230, 230, 230), (c - 7, c - 4), 4)
        pygame.draw.circle(bomb, (230, 230, 230), (c + 7, c - 4), 4)
        pygame.draw.arc(bomb, (230, 230, 230), (c - 8, c + 2, 16, 10), math.pi, math.tau, 2)
        pygame.draw.line(bomb, (90, 70, 40), (c + 8, c - r + 8), (c + 16, c - r - 8), 3)
        pygame.draw.circle(bomb, (255, 170, 40), (c + 18, c - r - 10), 5)
        self.whole["bomb"] = bomb

    def blit(self, dest: pygame.Surface, kind: str, x: float, y: float, angle: float, sign: int | None = None) -> None:
        if sign is None:
            sprite = self.whole.get(kind)
        else:
            halves = self.half.get(kind)
            sprite = None if halves is None else halves[0 if sign < 0 else 1]
        if sprite is None:
            return
        rotated = pygame.transform.rotate(sprite, -angle)
        dest.blit(rotated, rotated.get_rect(center=(int(x), int(y))))


class Audio:
    def __init__(self) -> None:
        self.available = False
        self.muted = False
        self.effects: dict[str, pygame.mixer.Sound] = {}
        if pygame.mixer.get_init() is None:
            return
        try:
            self.effects["start"] = self._tone(0.28, 420, 240)
            self.effects["slice"] = self._tone(0.09, 680, 180)
            self.effects["slice2"] = self._tone(0.1, 820, 220)
            self.effects["slice3"] = self._tone(0.12, 980, 260)
            self.effects["gold"] = self._tone(0.2, 880, 420)
            self.effects["miss"] = self._tone(0.18, 180, -80)
            self.effects["bomb"] = self._noise(0.38)
            self.effects["over"] = self._tone(0.55, 360, -180)
            self.available = True
        except pygame.error:
            self.available = False

    @staticmethod
    def _tone(duration: float, start_hz: float, sweep: float) -> pygame.mixer.Sound:
        sample_rate, sample_format, channels = pygame.mixer.get_init()
        if sample_format != -16:
            raise pygame.error("16-bit audio required")
        samples = array("h")
        total = int(duration * sample_rate)
        for index in range(total):
            t = index / sample_rate
            envelope = min(1.0, t / 0.008, (duration - t) / 0.03)
            freq = start_hz + sweep * (t / duration)
            value = int(clamp(0.35 * math.sin(2 * math.pi * freq * t) * envelope, -1, 1) * 32767)
            samples.extend([value] * channels)
        return pygame.mixer.Sound(buffer=samples.tobytes())

    @staticmethod
    def _noise(duration: float) -> pygame.mixer.Sound:
        sample_rate, sample_format, channels = pygame.mixer.get_init()
        if sample_format != -16:
            raise pygame.error("16-bit audio required")
        rng = random.Random(7)
        samples = array("h")
        total = int(duration * sample_rate)
        for index in range(total):
            t = index / sample_rate
            envelope = min(1.0, (duration - t) / 0.08)
            low = math.sin(2 * math.pi * (90 - 40 * t / duration) * t)
            value = int(clamp((0.25 * low + 0.2 * (rng.random() * 2 - 1)) * envelope, -1, 1) * 32767)
            samples.extend([value] * channels)
        return pygame.mixer.Sound(buffer=samples.tobytes())

    def play(self, name: str) -> None:
        if self.available and not self.muted and name in self.effects:
            self.effects[name].play()

    def toggle(self) -> None:
        self.muted = not self.muted
        if self.muted and self.available:
            pygame.mixer.stop()


class Renderer:
    def __init__(self) -> None:
        self.sprites = Sprites()
        self.font = pygame.font.SysFont("segoeui", 20)
        self.font_bold = pygame.font.SysFont("segoeui", 22, bold=True)
        self.score_font = pygame.font.SysFont("bahnschrift", 42, bold=True)
        self.big = pygame.font.SysFont("bahnschrift", 68, bold=True)
        self.mid = pygame.font.SysFont("bahnschrift", 28, bold=True)
        self.background = self._background()
        self.blade_layer = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)
        self.flash_layer = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)
        self.shadow_layer = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)
        self.panel = pygame.Surface((188, 78), pygame.SRCALPHA)
        self.panel.fill((16, 46, 34, 214))
        pygame.draw.rect(self.panel, (255, 255, 255, 70), self.panel.get_rect(), 2, border_radius=12)
        self.clouds = [(70, 78, 1.0, 16.0), (380, 46, 1.35, 11.0), (760, 96, 0.85, 20.0), (980, 60, 1.1, 14.0)]
        self.cloud_images = [self._make_cloud(scale) for _x, _y, scale, _speed in self.clouds]

    def _background(self) -> pygame.Surface:
        surf = pygame.Surface((WIDTH, HEIGHT))
        top = (118, 198, 255)
        horizon = (255, 214, 156)
        grass = (86, 176, 82)
        for y in range(HEIGHT):
            t = y / (HEIGHT - 1)
            if t < 0.62:
                color = lerp_color(top, horizon, t / 0.62)
            else:
                color = lerp_color(horizon, grass, (t - 0.62) / 0.38)
            pygame.draw.line(surf, color, (0, y), (WIDTH, y))
        pygame.draw.circle(surf, (255, 236, 170), (860, 108), 64)
        pygame.draw.circle(surf, (255, 250, 220), (860, 108), 40)
        pygame.draw.ellipse(surf, (64, 150, 68), (-120, 500, 1400, 360))
        pygame.draw.ellipse(surf, (98, 186, 90), (-40, 560, 1220, 280))
        for x, color in ((180, (232, 96, 122)), (260, (255, 214, 80)), (930, (120, 170, 255)), (1000, (255, 150, 70))):
            pygame.draw.circle(surf, color, (x, 628), 7)
            pygame.draw.circle(surf, (255, 250, 240), (x - 2, 626), 2)
        return surf

    def draw(self, screen: pygame.Surface, match: Match, blade: Blade, link: BladeLink) -> None:
        shake = int(match.shake)
        ox = random.randint(-shake, shake) if shake else 0
        oy = random.randint(-shake, shake) if shake else 0
        screen.blit(self.background, (0, 0))
        for image, (base_x, y, _scale, speed) in zip(self.cloud_images, self.clouds):
            cx = (base_x + match.elapsed * speed) % (WIDTH + 260) - 130
            screen.blit(image, (cx, y))
        self._tree(screen, 78, 470, 1.05)
        self._tree(screen, 1024, 486, 0.9)

        self.shadow_layer.fill((0, 0, 0, 0))
        for fruit in match.fruits:
            self._shadow(fruit.x + ox, fruit.y, fruit.r)
        for piece in match.pieces:
            self._shadow(piece.x + ox, piece.y, RADIUS.get(piece.kind, 28) * 0.7)
        screen.blit(self.shadow_layer, (0, 0))

        for fruit in match.fruits:
            self.sprites.blit(screen, fruit.kind, fruit.x + ox, fruit.y + oy, fruit.rot)
            if fruit.kind == "bomb":
                pulse = 36 + int(3 * math.sin(match.elapsed * 9))
                pygame.draw.circle(screen, (255, 70, 60), (int(fruit.x + ox), int(fruit.y + oy)), pulse, 3)
        for piece in match.pieces:
            self.sprites.blit(screen, piece.kind, piece.x + ox, piece.y + oy, piece.rot, piece.sign)

        self.shadow_layer.fill((0, 0, 0, 0))
        for particle in match.particles:
            alpha = int(255 * clamp(particle.life / particle.max_life, 0, 1))
            pygame.draw.circle(
                self.shadow_layer,
                (*particle.color, alpha),
                (int(particle.x + ox), int(particle.y + oy)),
                max(1, int(particle.radius)),
            )
        screen.blit(self.shadow_layer, (0, 0))

        self._blade(screen, blade, ox, oy)
        self._hud(screen, match, blade, link)
        if match.flash_a > 0:
            self.flash_layer.fill((*match.flash_rgb, int(match.flash_a)))
            screen.blit(self.flash_layer, (0, 0))
        if match.status != "playing" or match.paused:
            self._overlay(screen, match, blade, link)

    def _shadow(self, x: float, y: float, radius: float) -> None:
        height = clamp(y / HEIGHT, 0.15, 1.0)
        width = radius * (0.45 + 0.7 * height)
        alpha = int(50 * height)
        rect = pygame.Rect(0, 0, int(width * 2), 14)
        rect.center = (int(x), HEIGHT - 34)
        pygame.draw.ellipse(self.shadow_layer, (20, 50, 24, alpha), rect)

    def _make_cloud(self, scale: float) -> pygame.Surface:
        color = (255, 255, 255, 220)
        cloud = pygame.Surface((int(170 * scale), int(70 * scale)), pygame.SRCALPHA)
        width, height = cloud.get_size()
        pygame.draw.ellipse(cloud, color, (0, height // 3, int(width * 0.55), height // 2))
        pygame.draw.ellipse(cloud, color, (int(width * 0.28), 0, int(width * 0.4), int(height * 0.7)))
        pygame.draw.ellipse(cloud, color, (int(width * 0.48), height // 4, int(width * 0.5), int(height * 0.55)))
        return cloud

    def _tree(self, screen: pygame.Surface, x: int, y: int, scale: float) -> None:
        trunk_w = int(16 * scale)
        trunk_h = int(70 * scale)
        pygame.draw.rect(screen, (118, 78, 42), (x - trunk_w // 2, y, trunk_w, trunk_h), border_radius=4)
        pygame.draw.circle(screen, (42, 130, 64), (x, y), int(34 * scale))
        pygame.draw.circle(screen, (70, 168, 84), (x - int(22 * scale), y + int(8 * scale)), int(24 * scale))
        pygame.draw.circle(screen, (34, 112, 58), (x + int(20 * scale), y + int(4 * scale)), int(22 * scale))

    def _blade(self, screen: pygame.Surface, blade: Blade, ox: int, oy: int) -> None:
        self.blade_layer.fill((0, 0, 0, 0))
        points = blade.trail
        for index in range(1, len(points)):
            x1, y1, life = points[index - 1]
            x2, y2, _life2 = points[index]
            fade = clamp(life / TRAIL_LIFE, 0, 1)
            width = max(2, int(18 * fade))
            start = (int(x1 + ox), int(y1 + oy))
            end = (int(x2 + ox), int(y2 + oy))
            pygame.draw.line(self.blade_layer, (255, 255, 255, int(90 * fade)), start, end, width + 10)
            pygame.draw.line(self.blade_layer, (255, 255, 255, int(230 * fade)), start, end, width)
            pygame.draw.line(self.blade_layer, (255, 236, 150, int(255 * fade)), start, end, max(1, width // 3))
            pygame.draw.circle(self.blade_layer, (255, 255, 255, int(200 * fade)), end, max(2, width // 3))
        screen.blit(self.blade_layer, (0, 0))
        pygame.draw.circle(screen, WHITE, (int(blade.x + ox), int(blade.y + oy)), 5)
        pygame.draw.circle(screen, (255, 214, 90), (int(blade.x + ox), int(blade.y + oy)), 2)

    def _hud(self, screen: pygame.Surface, match: Match, blade: Blade, link: BladeLink) -> None:
        screen.blit(self.panel, (16, 14))
        screen.blit(self.font.render("SCORE", True, CREAM), (30, 20))
        screen.blit(self.score_font.render(str(match.score), True, GOLD), (28, 40))
        best = self.font.render(f"BEST {match.best}", True, CREAM)
        self._shadow_text(screen, self.font, f"BEST {match.best}", CREAM, (WIDTH - best.get_width() - 24, 18))
        for index in range(3):
            color = (214, 48, 52) if index < match.lives else (120, 140, 124)
            self._heart(screen, WIDTH - 36 - index * 28, 58, color)

        for popup in match.popups:
            alpha = int(255 * clamp(popup.life / popup.max_life, 0, 1))
            text = self.font_bold.render(popup.text, True, GOLD)
            text.set_alpha(alpha)
            screen.blit(text, text.get_rect(center=(int(popup.x), int(popup.y))))
        if match.banner_life > 0 and match.banner:
            banner = self.big.render(match.banner, True, WHITE)
            banner.set_alpha(int(255 * clamp(match.banner_life / 0.55, 0, 1)))
            screen.blit(banner, banner.get_rect(center=(WIDTH // 2, 118)))

        show_help = match.status == "playing" and not match.paused and (blade.help_timer > 0 or not link.live)
        if show_help:
            if link.live:
                grip = PRESETS[blade.preset][0]
                detail = f"{grip}   gain {blade.gain:.0f}   spin {link.mag:.0f}   1/2 flip   3 grip   [ ] size"
            elif link.other_firmware:
                detail = link.message
            else:
                detail = link.message
            self._shadow_text(screen, self.font, detail, CREAM, (16, HEIGHT - 32))

    def _overlay(self, screen: pygame.Surface, match: Match, blade: Blade, link: BladeLink) -> None:
        shade = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)
        shade.fill((16, 32, 24, 120))
        screen.blit(shade, (0, 0))
        if match.paused and match.status == "playing":
            self._card(screen, "PAUSED", "Press P to keep slicing", "")
            return
        if match.status == "over":
            self._card(
                screen,
                "SPLAT",
                match.reason,
                f"SCORE {match.score}    BEST {match.best}    COMBO {match.best_combo}",
            )
            hint = "Swing, click, or press Space"
            line = self.font.render(hint, True, CREAM)
            screen.blit(line, line.get_rect(center=(WIDTH // 2, HEIGHT // 2 + 108)))
            return

        card = pygame.Surface((760, 340), pygame.SRCALPHA)
        card.fill((16, 40, 30, 176))
        pygame.draw.rect(card, (255, 255, 255, 50), card.get_rect(), 2, border_radius=18)
        screen.blit(card, card.get_rect(center=(WIDTH // 2, HEIGHT // 2 + 10)))
        title = self.big.render("FRUIT SLASH", True, GOLD)
        screen.blit(title, title.get_rect(center=(WIDTH // 2, HEIGHT // 2 - 118)))
        lines = [
            "Swing the ESP32 like a knife. Flat board, USB toward you.",
            "Twist for left and right. Nod for up and down.",
            "Space, click, or a big swing starts the round.",
            "1 flip sideways    2 flip up/down    3 change grip    [ ] size",
            "C center the grip    P pause    M mute    mouse works unplugged",
        ]
        for index, text in enumerate(lines):
            line = self.font.render(text, True, CREAM)
            screen.blit(line, line.get_rect(center=(WIDTH // 2, HEIGHT // 2 - 48 + index * 28)))
        if link.live:
            live = self.font_bold.render(f"Board live  ·  {link.mag:.0f} deg/s", True, (150, 255, 170))
        else:
            live = self.font_bold.render(link.message, True, (255, 196, 140))
        screen.blit(live, live.get_rect(center=(WIDTH // 2, HEIGHT // 2 + 132)))

    def _card(self, screen: pygame.Surface, title: str, reason: str, score_line: str) -> None:
        card = pygame.Surface((680, 250), pygame.SRCALPHA)
        card.fill((16, 40, 30, 188))
        pygame.draw.rect(card, (255, 255, 255, 50), card.get_rect(), 2, border_radius=18)
        screen.blit(card, card.get_rect(center=(WIDTH // 2, HEIGHT // 2)))
        heading = self.big.render(title, True, GOLD)
        screen.blit(heading, heading.get_rect(center=(WIDTH // 2, HEIGHT // 2 - 58)))
        detail = self.mid.render(reason, True, WHITE)
        screen.blit(detail, detail.get_rect(center=(WIDTH // 2, HEIGHT // 2 + 8)))
        if score_line:
            line = self.font.render(score_line, True, CREAM)
            screen.blit(line, line.get_rect(center=(WIDTH // 2, HEIGHT // 2 + 52)))

    def _heart(self, screen: pygame.Surface, x: int, y: int, color: tuple[int, int, int]) -> None:
        pygame.draw.circle(screen, color, (x - 5, y), 6)
        pygame.draw.circle(screen, color, (x + 5, y), 6)
        pygame.draw.polygon(screen, color, [(x - 11, y + 2), (x + 11, y + 2), (x, y + 16)])

    def _shadow_text(self, screen: pygame.Surface, font: pygame.font.Font, text: str, color: tuple[int, int, int], pos: tuple[int, int]) -> None:
        shadow = font.render(text, True, (20, 40, 24))
        screen.blit(shadow, (pos[0] + 1, pos[1] + 1))
        screen.blit(font.render(text, True, color), pos)


def collect_cuts(blade: Blade, link: BladeLink, dt: float, use_mouse: bool) -> list[tuple[float, float, float, float]]:
    cuts: list[tuple[float, float, float, float]] = []
    if link.live:
        slashed = False
        for gx, gy, gz in link.samples:
            segment = blade.step(gx, gy, gz, 0.01)
            if segment is not None:
                slashed = True
                cuts.append(segment)
        if not slashed:
            blade.coast(dt)
    elif use_mouse:
        segment = blade.follow_pointer(*pygame.mouse.get_pos())
        if segment is not None:
            cuts.append(segment)
    return cuts


def main() -> None:
    parser = argparse.ArgumentParser(description="Fruit Slash for ESP32 + MPU6050")
    parser.add_argument("--port", help="Serial port, for example COM5 (default: auto-detect)")
    parser.add_argument("--self-test", action="store_true", help="Run collision and render checks, then exit")
    args = parser.parse_args()
    if args.self_test:
        os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
        os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

    pygame.mixer.pre_init(frequency=22050, size=-16, channels=1, buffer=512)
    pygame.init()
    if args.self_test:
        try:
            run_self_test()
        finally:
            pygame.quit()
        return

    screen = pygame.display.set_mode((WIDTH, HEIGHT), pygame.FULLSCREEN | pygame.SCALED)
    pygame.display.set_caption("Fruit Slash — ESP32 MPU6050")
    clock = pygame.time.Clock()
    match = Match()
    blade = Blade()
    renderer = Renderer()
    audio = Audio()
    link = BladeLink(args.port)
    was_live = False
    running = True
    try:
        while running:
            dt = min(clock.tick(FPS) / 1000.0, 0.05)
            link.update()
            if link.centered:
                blade.home()
            if link.live and not was_live:
                print(link.message, flush=True)
                blade.home()
            if was_live and not link.live:
                blade.pointer_fresh = True
            was_live = link.live

            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    running = False
                elif event.type == pygame.KEYDOWN:
                    if event.key == pygame.K_ESCAPE:
                        running = False
                    elif event.key == pygame.K_SPACE:
                        match.request_start = True
                    elif event.key == pygame.K_p and match.status == "playing":
                        match.paused = not match.paused
                    elif event.key == pygame.K_r:
                        match.start()
                    elif event.key == pygame.K_m:
                        audio.toggle()
                    elif event.key == pygame.K_c:
                        link.center()
                        blade.home()
                        blade.nudge_help()
                    elif event.key == pygame.K_1:
                        blade.sign_x *= -1
                        blade.nudge_help()
                    elif event.key == pygame.K_2:
                        blade.sign_y *= -1
                        blade.nudge_help()
                    elif event.key == pygame.K_3:
                        blade.preset = (blade.preset + 1) % len(PRESETS)
                        blade.nudge_help()
                    elif event.key == pygame.K_LEFTBRACKET:
                        blade.gain = clamp(blade.gain - 2, 8, 40)
                        blade.nudge_help()
                    elif event.key == pygame.K_RIGHTBRACKET:
                        blade.gain = clamp(blade.gain + 2, 8, 40)
                        blade.nudge_help()
                elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
                    match.request_start = True

            pygame.mouse.set_visible(not link.live)
            cuts = collect_cuts(blade, link, dt, use_mouse=not link.live)
            blade.age(dt)
            match.update(dt, cuts)
            for name in match.events:
                audio.play(name)
            renderer.draw(screen, match, blade, link)
            pygame.display.flip()
    finally:
        link.close()
        pygame.quit()


def run_self_test() -> None:
    assert point_segment_distance(0, 0, -10, 0, 10, 0) == 0
    assert abs(point_segment_distance(0, 5, -10, 0, 10, 0) - 5) < 1e-6
    assert parse_slash("SLASH,1,-2,3,4,5") == (1, -2, 3, 4, 5)
    assert parse_slash("IMU,1,2") is None
    assert parse_slash("SLASH,nan,1,1,1,1") is None
    assert map_rates(10, 20, 30, 0, 1, 1) == (30, 10)
    assert map_rates(10, 20, 30, 1, -1, 1) == (-20, 10)

    blade = Blade()
    blade.home()
    blade.sign_x = 1.0
    blade.sign_y = 1.0
    assert blade.step(0, 0, 40, 0.01) is None
    origin = blade.x
    for _ in range(6):
        blade.step(0, 0, 500, 0.01)
    assert blade.x - origin > 200

    match = Match(random.Random(1))
    assert match.status == "ready"
    match.update(0.016, [(0, 0, 30, 0)])
    assert match.status == "ready"
    match.update(0.016, [(0, 300, 400, 300)])
    assert match.status == "playing"
    assert len(match.fruits) == 3

    match.fruits.clear()
    match.fruits.append(Fruit("apple", 300, 300, 0, 0, 32))
    match.fruits.append(Fruit("apple", 520, 300, 0, 0, 32))
    match.combo = 0
    match.since_slice = 1
    match.update(0.016, [(80, 300, 760, 300)])
    assert match.score == 30
    assert match.combo == 2
    assert match.banner == "NICE"
    assert len(match.pieces) == 4

    match = Match(random.Random(2))
    match.start()
    match.fruits.clear()
    match.pieces.clear()
    match.fruits.append(Fruit("bomb", 400, 280, 0, 0, 31))
    match.update(0.016, [(200, 280, 600, 280)])
    assert match.status == "over"
    assert match.score == 0

    match = Match(random.Random(3))
    match.start()
    match.fruits.clear()
    match.lives = 3
    for _ in range(2):
        match.fruits.append(Fruit("apple", 200, HEIGHT + 80, 0, 200, 32))
        match.update(0.016, [])
    assert match.lives == 1
    assert match.status == "playing"
    match.fruits.append(Fruit("apple", 200, HEIGHT + 80, 0, 200, 32))
    match.update(0.016, [])
    assert match.lives == 0
    assert match.status == "over"

    match = Match(random.Random(4))
    match.start()
    match.fruits.clear()
    match.fruits.append(Fruit("bomb", 100, HEIGHT + 90, 0, 220, 31))
    match.update(0.016, [])
    assert match.lives == 3
    assert match.status == "playing"

    screen = pygame.display.set_mode((WIDTH, HEIGHT))
    renderer = Renderer()
    link = BladeLink(None)
    link.message = "No ESP32 connected — drag the mouse to slice"
    blade = Blade()
    blade.trail = [(180, 250, TRAIL_LIFE), (420, 300, TRAIL_LIFE), (760, 250, TRAIL_LIFE)]
    match = Match(random.Random(5))
    match.status = "playing"
    match.score = 120
    match.best = 240
    match.lives = 2
    match.banner = "JUICY"
    match.banner_life = 0.4
    match.fruits = [
        Fruit("watermelon", 620, 250, 0, -40, RADIUS["watermelon"], 12, 20),
        Fruit("apple", 360, 320, 20, -20, RADIUS["apple"]),
        Fruit("orange", 820, 300, -10, 10, RADIUS["orange"]),
        Fruit("banana", 500, 180, 0, 30, RADIUS["banana"], 20, 40),
        Fruit("bomb", 240, 400, 0, -10, RADIUS["bomb"]),
        Fruit("golden", 700, 420, 0, -30, RADIUS["golden"]),
        Fruit("coconut", 460, 460, 0, -10, RADIUS["coconut"]),
    ]
    match.pieces = [Piece("watermelon", 1, 560, 390, 40, -20, 30, 40, 0.6), Piece("watermelon", -1, 500, 400, -40, -10, 30, -40, 0.6)]
    match.particles = [Particle(600, 300, 20, -40, 0.4, 0.5, (214, 42, 58), 4)]
    match.popups = [Popup(360, 280, "+20", 0.5, 0.7)]
    renderer.draw(screen, match, blade, link)
    pygame.display.flip()
    out_dir = os.environ.get("TEMP", ".")
    play_path = os.path.join(out_dir, "fruit_slash_play.png")
    pygame.image.save(screen, play_path)

    ready = Match(random.Random(6))
    blade.home()
    blade.trail.clear()
    renderer.draw(screen, ready, blade, link)
    pygame.display.flip()
    ready_path = os.path.join(out_dir, "fruit_slash_ready.png")
    pygame.image.save(screen, ready_path)
    for path in (play_path, ready_path):
        if os.path.getsize(path) < 10000:
            raise SystemExit(f"render looked empty: {path}")
    print("self-test ok")
    print(play_path)
    print(ready_path)


if __name__ == "__main__":
    main()
