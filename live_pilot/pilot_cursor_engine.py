"""Minimal white wedge pointer with a fixed tip and time-based motion."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFilter

# Motion timing & tactile constants
_STREAM_WINDOW_S = 0.055
_STREAM_MAX_STEP_PX = 210.0
_STREAM_FOLLOW_MIN_S = 0.018
_STREAM_FOLLOW_MAX_S = 0.036
_CLICK_ANIM_DURATION_S = 0.155
_MAX_TILT_RAD = 0.24
_SETTLE_EPS_PX = 0.25
_SETTLE_ANGLE_EPS = 0.006


# The supplied reference has a solid triangular silhouette. Its tip is the
# origin. At 1.32x desktop scale the other two vertices are (20,20), (6,28).
POINTER_TRIANGLE = ((0.0, 0.0), (15.15, 15.15), (4.55, 21.2))


def compute_click_press_scale(click_prog: Optional[float], press_amount: float = 0.0) -> float:
    """Compute restrained press-down & spring-back scale factor around the tip hotspot.

    - Pressing down contracts cleanly to ~0.90x (around the fixed tip `(0,0)`).
    - Rebounds smoothly with a tiny ~1.015x breath before settling cleanly at 1.0x.
    """
    extra = max(0.0, min(1.0, float(press_amount)))
    scale_from_prog = 1.0
    if click_prog is not None and 0.0 <= click_prog <= 1.0:
        p = float(click_prog)
        if p < 0.28:
            u = p / 0.28
            e = 1.0 - (1.0 - u) ** 2.2
            scale_from_prog = 1.0 - 0.105 * e
        elif p < 0.72:
            u = (p - 0.28) / 0.44
            e = 3.0 * u * u - 2.0 * u * u * u
            scale_from_prog = 0.895 + 0.120 * e  # peaks gently at 1.015
        else:
            u = (p - 0.72) / 0.28
            e = 1.0 - (1.0 - u) ** 2.0
            scale_from_prog = 1.015 - 0.015 * e
    if extra > 0.0:
        return min(scale_from_prog, 1.0 - 0.105 * extra)
    return scale_from_prog


def compute_click_press_depth(click_prog: Optional[float], press_amount: float = 0.0) -> float:
    """Normalized [0, 1] press depth used to tighten the drop shadow while pressing."""
    s = compute_click_press_scale(click_prog, press_amount)
    return max(0.0, min(1.0, (1.0 - s) / 0.105))


# ---------------------------------------------------------------------------
# High-craft RGBA sprite renderer
# ---------------------------------------------------------------------------

def _transform_points(
    pts: Sequence[Tuple[float, float]],
    *,
    hot: Tuple[int, int],
    scale: float,
    ca: float,
    sa: float,
    ss: float,
    off_x: float = 0.0,
    off_y: float = 0.0,
) -> List[Tuple[float, float]]:
    hx, hy = float(hot[0]), float(hot[1])
    out: List[Tuple[float, float]] = []
    for px, py in pts:
        sx = px * scale
        sy = py * scale
        rx = sx * ca - sy * sa
        ry = sx * sa + sy * ca
        out.append(((hx + rx + off_x) * ss, (hy + ry + off_y) * ss))
    return out


def render_pilot_cursor_rgba(
    *,
    angle_rad: float = 0.0,
    scale: float = 1.0,
    click_ring_prog: Optional[float] = None,
    press_amount: float = 0.0,
    ss: int = 4,
) -> Tuple[Image.Image, Tuple[int, int]]:
    """Draw a solid warm-white triangle with a soft contrast edge, pivoted at its tip."""
    scale = max(0.5, float(scale))
    ss = max(1, int(ss))
    pad = math.ceil(21 * scale) + 4
    side = pad + math.ceil(30 * scale) + 4
    hot = (pad, pad)
    size = (side * ss, side * ss)
    unit = scale * ss
    points = _transform_points(
        POINTER_TRIANGLE, hot=hot, scale=scale * compute_click_press_scale(click_ring_prog, press_amount),
        ca=math.cos(angle_rad), sa=math.sin(angle_rad), ss=ss,
    )
    # Blur only the alpha mask. Keep a slim neutral edge against white surfaces.
    mask = Image.new("L", size, 0)
    offset = (1.05 - 0.5 * compute_click_press_depth(click_ring_prog, press_amount)) * unit
    ImageDraw.Draw(mask).polygon([(x + 0.35 * unit, y + offset) for x, y in points], fill=142)
    shadow = Image.new("RGBA", size, (12, 10, 8, 0))
    shadow.putalpha(mask.filter(ImageFilter.GaussianBlur(1.3 * unit)))
    if click_ring_prog is not None and 0 <= click_ring_prog < 1:
        t = click_ring_prog
        radius = (4 + 12 * (1 - (1 - t)**2)) * unit
        c = pad * ss
        ring = Image.new("RGBA", size)
        draw = ImageDraw.Draw(ring)
        for extra, color, opacity in ((0.6, (18, 16, 15), 60), (0, (255, 253, 248), 175)):
            r = radius + extra * unit
            draw.ellipse((c-r, c-r, c+r, c+r), outline=(*color, round(opacity*(1-t))),
                         width=max(1, round((1 + extra) * unit)))
        shadow = Image.alpha_composite(shadow, ring)
    body = Image.new("RGBA", size)
    draw = ImageDraw.Draw(body)
    draw.line([*points, points[0]], fill=(26, 22, 18, 120), width=max(1, round(1.05*unit)), joint="curve")
    draw.polygon(points, fill=(255, 253, 248, 255))
    img = Image.alpha_composite(shadow, body)
    if ss > 1:
        img = img.resize((side, side), Image.Resampling.LANCZOS)
    return img, hot


def plan_move_duration_s(distance_px: float, *, streaming: bool = False) -> float:
    """Compute natural real-time motion duration from distance.

    - Streaming waypoints (e.g. `visual_mouse._animate_overlay_to` every ~12-16ms):
      uses a tiny 18-36ms blend window to eliminate stair-stepping without double-lag.
    - Direct jumps / retargets: Fitts-inspired sqrt scaling bounded in [0.075s, 0.23s]
      so short hops feel crisp and cross-screen glides stay fast and graceful.
    """
    d = max(0.0, float(distance_px))
    if d < _SETTLE_EPS_PX:
        return 0.0
    if streaming:
        return max(_STREAM_FOLLOW_MIN_S, min(_STREAM_FOLLOW_MAX_S, 0.018 + d * 0.00018))
    return max(0.075, min(0.228, 0.062 + 0.0068 * math.sqrt(d)))


@dataclass
class CursorFrameState:
    x: float
    y: float
    angle_rad: float
    click_ring_prog: Optional[float]
    press_scale: float
    animating: bool
    at_target: bool


class PilotCursorMotion:
    """Real-time, C1 velocity-continuous motion & tactile click state machine.

    Zero sleeps, pure monotonic timestamp math.
    """

    def __init__(self, x: float = 0.0, y: float = 0.0, angle_rad: float = 0.0) -> None:
        self.pos_x: float = float(x)
        self.pos_y: float = float(y)
        self.vel_x: float = 0.0
        self.vel_y: float = 0.0
        self.angle_rad: float = float(angle_rad)

        self._seg_start_x: float = self.pos_x
        self._seg_start_y: float = self.pos_y
        self._seg_target_x: float = self.pos_x
        self._seg_target_y: float = self.pos_y
        self._seg_m0_x: float = 0.0
        self._seg_m0_y: float = 0.0
        self._seg_start_ts: float = 0.0
        self._seg_dur_s: float = 0.0
        self._seg_use_hermite: bool = False
        self._moving: bool = False

        self._last_step_ts: Optional[float] = None
        self._last_cmd_ts: Optional[float] = None
        self._last_cmd_target: Tuple[float, float] = (self.pos_x, self.pos_y)

        self._pending_click: bool = False
        self._click_start_ts: Optional[float] = None

    def sync_external_state(self, x: float, y: float, angle_rad: float) -> None:
        """Align internal pose if an external caller or test mutated position directly."""
        if abs(float(x) - self.pos_x) > 1e-3 or abs(float(y) - self.pos_y) > 1e-3:
            self.pos_x = float(x)
            self.pos_y = float(y)
            self.vel_x = 0.0
            self.vel_y = 0.0
            self._seg_start_x = self.pos_x
            self._seg_start_y = self.pos_y
            if not self._moving:
                self._seg_target_x = self.pos_x
                self._seg_target_y = self.pos_y
        self.angle_rad = float(angle_rad)

    def reset(self, *, x: Optional[float] = None, y: Optional[float] = None) -> None:
        """Immediate emergency stop / hide reset — clears velocity, tilt, pending click, ripple."""
        if x is not None:
            self.pos_x = float(x)
        if y is not None:
            self.pos_y = float(y)
        self.vel_x = 0.0
        self.vel_y = 0.0
        self.angle_rad = 0.0
        self._seg_start_x = self.pos_x
        self._seg_start_y = self.pos_y
        self._seg_target_x = self.pos_x
        self._seg_target_y = self.pos_y
        self._seg_m0_x = 0.0
        self._seg_m0_y = 0.0
        self._seg_dur_s = 0.0
        self._seg_use_hermite = False
        self._moving = False
        self._pending_click = False
        self._click_start_ts = None
        self._last_step_ts = None
        self._last_cmd_ts = None
        self._last_cmd_target = (self.pos_x, self.pos_y)

    @property
    def target(self) -> Tuple[float, float]:
        return (self._seg_target_x, self._seg_target_y)

    def set_target(self, tx: float, ty: float, *, now: float, click: bool = False) -> None:
        """Register a new target (or streaming waypoint), preserving velocity smoothly."""
        # Advance pose up to `now` before splicing a new trajectory segment
        if self._last_step_ts is not None and now > self._last_step_ts:
            self._advance_motion(now)
        elif self._last_step_ts is None:
            self._last_step_ts = now

        ntx, nty = float(tx), float(ty)
        dist = math.hypot(ntx - self.pos_x, nty - self.pos_y)
        prev_cmd_ts = self._last_cmd_ts
        cmd_dt = (now - prev_cmd_ts) if prev_cmd_ts is not None else 999.0
        step_delta = math.hypot(ntx - self._last_cmd_target[0], nty - self._last_cmd_target[1])

        is_streaming = (
            prev_cmd_ts is not None
            and 0.0 <= cmd_dt <= _STREAM_WINDOW_S
            and step_delta <= _STREAM_MAX_STEP_PX
        )
        self._last_cmd_ts = now
        self._last_cmd_target = (ntx, nty)

        # Already essentially on the target hotspot
        if dist <= 1.2:
            self.pos_x = ntx
            self.pos_y = nty
            self._seg_start_x = ntx
            self._seg_start_y = nty
            self._seg_target_x = ntx
            self._seg_target_y = nty
            self._seg_dur_s = 0.0
            self._moving = False
            self.vel_x = 0.0
            self.vel_y = 0.0
            if click:
                self._pending_click = False
                self._click_start_ts = now
            return

        # Re-target to the exact same destination already in flight: don't restart curve!
        if self._moving and math.hypot(ntx - self._seg_target_x, nty - self._seg_target_y) < 0.5:
            if click:
                self._pending_click = True
            return

        dur = plan_move_duration_s(dist, streaming=is_streaming)
        self._seg_start_x = self.pos_x
        self._seg_start_y = self.pos_y
        self._seg_target_x = ntx
        self._seg_target_y = nty
        self._seg_start_ts = now
        self._seg_dur_s = dur
        self._moving = True

        speed = math.hypot(self.vel_x, self.vel_y)
        if speed > 25.0 and dur > 1e-4:
            # C1 continuous cubic Hermite spline with strict overshoot clamp
            mx = self.vel_x * dur
            my = self.vel_y * dur
            dx = ntx - self.pos_x
            dy = nty - self.pos_y
            ux, uy = dx / dist, dy / dist
            # Clamp longitudinal & lateral tangent components so we curve smoothly without overshooting
            m_par = mx * ux + my * uy
            m_perp_x = mx - m_par * ux
            m_perp_y = my - m_par * uy
            m_perp_len = math.hypot(m_perp_x, m_perp_y)
            max_par = min(1.22 * dist, 280.0)
            min_par = -0.35 * dist
            m_par = max(min_par, min(max_par, m_par))
            max_perp = min(0.55 * dist, 160.0)
            if m_perp_len > max_perp and m_perp_len > 1e-5:
                s = max_perp / m_perp_len
                m_perp_x *= s
                m_perp_y *= s
            self._seg_m0_x = m_par * ux + m_perp_x
            self._seg_m0_y = m_par * uy + m_perp_y
            self._seg_use_hermite = True
        else:
            self._seg_m0_x = 0.0
            self._seg_m0_y = 0.0
            self._seg_use_hermite = False

        if click:
            # Delay click ripple until the hotspot actually lands on target!
            self._pending_click = True
            self._click_start_ts = None

    def _advance_motion(self, now: float) -> None:
        if self._last_step_ts is None:
            dt = 0.0
        else:
            dt = max(0.0, min(0.10, now - self._last_step_ts))
        self._last_step_ts = now

        if self._moving:
            if self._seg_dur_s <= 1e-5:
                u = 1.0
            else:
                u = max(0.0, min(1.0, (now - self._seg_start_ts) / self._seg_dur_s))

            dx = self._seg_target_x - self._seg_start_x
            dy = self._seg_target_y - self._seg_start_y
            if u >= 1.0:
                self.pos_x = self._seg_target_x
                self.pos_y = self._seg_target_y
                self.vel_x = 0.0
                self.vel_y = 0.0
                self._moving = False
                if self._pending_click:
                    self._pending_click = False
                    self._click_start_ts = now
            elif self._seg_use_hermite:
                u2 = u * u
                u3 = u2 * u
                h01 = -2.0 * u3 + 3.0 * u2
                h10 = u3 - 2.0 * u2 + u
                self.pos_x = self._seg_start_x + h01 * dx + h10 * self._seg_m0_x
                self.pos_y = self._seg_start_y + h01 * dy + h10 * self._seg_m0_y
                dh01 = -6.0 * u2 + 6.0 * u
                dh10 = 3.0 * u2 - 4.0 * u + 1.0
                inv_t = 1.0 / self._seg_dur_s
                self.vel_x = (dh01 * dx + dh10 * self._seg_m0_x) * inv_t
                self.vel_y = (dh01 * dy + dh10 * self._seg_m0_y) * inv_t
            else:
                # Snappy-response, silky zero-velocity landing blend (no sluggish takeoff, no trailing tail)
                om = 1.0 - u
                s_ease_out = 1.0 - om * om * om
                s_smooth = 3.0 * u * u - 2.0 * u * u * u
                s = 0.62 * s_ease_out + 0.38 * s_smooth
                ds_du = 0.62 * (3.0 * om * om) + 0.38 * (6.0 * u * om)
                self.pos_x = self._seg_start_x + dx * s
                self.pos_y = self._seg_start_y + dy * s
                inv_t = 1.0 / self._seg_dur_s
                self.vel_x = dx * ds_du * inv_t
                self.vel_y = dy * ds_du * inv_t

        # Velocity-driven subtle tilt with natural exponential settle
        if self._moving:
            target_angle = max(-_MAX_TILT_RAD, min(_MAX_TILT_RAD, self.vel_x / 2600.0))
            rate = 24.0
        else:
            target_angle = 0.0
            rate = 34.0

        if dt > 0.0:
            blend = 1.0 - math.exp(-dt * rate)
            self.angle_rad += (target_angle - self.angle_rad) * blend
        if not self._moving and abs(self.angle_rad) < _SETTLE_ANGLE_EPS:
            self.angle_rad = 0.0

    def is_animating(self, now: float) -> bool:
        if self._moving or self._pending_click or abs(self.angle_rad) >= _SETTLE_ANGLE_EPS:
            return True
        if self._click_start_ts is not None:
            if (now - self._click_start_ts) < _CLICK_ANIM_DURATION_S:
                return True
            # Still needs one final clean frame to clear the ring when click just finished
            return True
        return False

    def step(self, now: float) -> CursorFrameState:
        """Advance cursor physics to `now` and return the frame render state."""
        self._advance_motion(now)

        click_prog: Optional[float] = None
        if self._click_start_ts is not None:
            elapsed = now - self._click_start_ts
            if elapsed < 0.0:
                click_prog = 0.0
            elif elapsed < _CLICK_ANIM_DURATION_S:
                click_prog = elapsed / _CLICK_ANIM_DURATION_S
            else:
                # Completed: clear click state so this frame renders clean resting cursor
                self._click_start_ts = None
                click_prog = None

        press_scale = compute_click_press_scale(click_prog)
        at_target = not self._moving
        animating = (
            self._moving
            or self._pending_click
            or abs(self.angle_rad) >= _SETTLE_ANGLE_EPS
            or self._click_start_ts is not None
        )
        return CursorFrameState(
            x=self.pos_x,
            y=self.pos_y,
            angle_rad=self.angle_rad,
            click_ring_prog=click_prog,
            press_scale=press_scale,
            animating=animating,
            at_target=at_target,
        )
