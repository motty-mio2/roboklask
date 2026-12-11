import time
from pathlib import Path

import numpy as np
import onnxruntime as ort

from python.domain.config import Config
from python.domain.model.robot_xy import RobotXY


def _calculate_angle(v1: np.ndarray, v2: np.ndarray) -> float:
    """Compute the angle [0, pi] between two 2D vectors."""
    norm1 = float(np.linalg.norm(v1))
    norm2 = float(np.linalg.norm(v2))
    if norm1 < 1e-8 or norm2 < 1e-8:
        return 0.0
    cos_theta = float(np.clip(np.dot(v1, v2) / (norm1 * norm2), -1.0, 1.0))
    return float(np.arccos(cos_theta))


class Runtime:
    """ONNX policy runtime with coordinate conversion, velocity estimation, and safety limits."""

    OBS_DIM = 12

    def __init__(
        self,
        use_onnx: bool = True,
        model_path: Path | None = None,
        config: Config | None = None,
    ) -> None:
        self.config = config or Config()
        self.use_onnx = use_onnx
        if self.use_onnx:
            self.model_path = model_path or self.config.model_path
            self.session = ort.InferenceSession(self.model_path)  # type: ignore

        self.step_dt = 1.0 / self.config.inference_hz
        self.max_dv = self.config.motor_max_accel * self.step_dt
        self.own_goal = np.array(self.config.own_goal, dtype=np.float64)
        self.opponent_goal = np.array(self.config.opponent_goal, dtype=np.float64)

        self.prev_ball_m: np.ndarray | None = None
        self.prev_striker_m: np.ndarray | None = None
        self.prev_time: float | None = None
        self.prev_vel = np.zeros(2, dtype=np.float64)
        self.ball_vel_ema = np.zeros(2, dtype=np.float64)
        self.striker_vel_ema = np.zeros(2, dtype=np.float64)
        self.cmd_pos_m: np.ndarray | None = None

    def mcu_to_world_striker(self, striker: RobotXY) -> np.ndarray:
        """Convert MCU normalized striker coordinates to canonical board coordinates [m]."""
        x_norm = -striker.x if self.config.mcu_flip_x else striker.x
        x_m = x_norm * self.config.striker_x_limit[1]

        y_min, y_max = self.config.striker_y_limit
        y_span = y_max - y_min
        if self.config.mcu_y_front_is_zero:
            y_m = y_max - striker.y * y_span
        else:
            y_m = y_min + striker.y * y_span
        return np.array([x_m, y_m], dtype=np.float64)

    def world_to_mcu_striker(self, pos_m: np.ndarray) -> RobotXY:
        """Convert canonical board coordinates [m] to MCU normalized striker coordinates."""
        x_norm = float(pos_m[0]) / self.config.striker_x_limit[1]
        if self.config.mcu_flip_x:
            x_norm = -x_norm

        y_min, y_max = self.config.striker_y_limit
        y_span = y_max - y_min
        if self.config.mcu_y_front_is_zero:
            y_norm = (y_max - float(pos_m[1])) / y_span
        else:
            y_norm = (float(pos_m[1]) - y_min) / y_span

        return RobotXY(
            x=max(-1.0, min(1.0, x_norm)),
            y=max(0.0, min(1.0, y_norm)),
        )

    def camera_to_world_ball(self, ball: RobotXY) -> np.ndarray:
        """Convert camera normalized ball coordinates to canonical board coordinates [m]."""
        bx = ball.y if self.config.ball_swap_xy else ball.x
        by = ball.x if self.config.ball_swap_xy else ball.y

        if self.config.ball_flip_x:
            bx = -bx if not self.config.ball_x_zero_to_one else (1.0 - bx)
        if self.config.ball_flip_y:
            by = -by if not self.config.ball_y_zero_to_one else (1.0 - by)

        if self.config.ball_x_zero_to_one:
            x_m = (bx * 2.0 - 1.0) * self.config.board_x_half
        else:
            x_m = bx * self.config.board_x_half

        if self.config.ball_y_zero_to_one:
            y_m = (by * 2.0 - 1.0) * self.config.board_y_half
        else:
            y_m = by * self.config.board_y_half
        return np.array([x_m, y_m], dtype=np.float64)

    def _build_observation(
        self,
        own_pos: np.ndarray,
        own_vel: np.ndarray,
        ball_pos: np.ndarray,
        ball_vel: np.ndarray,
    ) -> np.ndarray:
        v_own_to_ball = ball_pos - own_pos
        v_own_to_goal = self.opponent_goal - own_pos

        ang_own_ball_goal = _calculate_angle(v_own_to_ball, v_own_to_goal)
        dist_ball_own_goal = float(np.linalg.norm(ball_pos - self.own_goal))
        dist_ball_other_goal = float(np.linalg.norm(ball_pos - self.opponent_goal))
        dist_ball_own = float(np.linalg.norm(v_own_to_ball))

        return np.array(
            [
                own_pos[0],
                own_pos[1],
                own_vel[0],
                own_vel[1],
                ball_pos[0],
                ball_pos[1],
                ball_vel[0],
                ball_vel[1],
                ang_own_ball_goal,
                dist_ball_own_goal,
                dist_ball_other_goal,
                dist_ball_own,
            ],
            dtype=np.float32,
        )

    def _apply_collision_avoidance(self, vel: np.ndarray, pos_m: np.ndarray) -> np.ndarray:
        v_out = vel.copy()
        decel = self.config.collision_avoidance_decel_dist
        min_clr = self.config.collision_avoidance_min_clearance
        safe_zone = decel + self.config.peg_radius
        max_vel = self.config.motor_max_velocity

        x_min, x_max = self.config.striker_x_limit
        y_min, y_max = self.config.striker_y_limit

        dist_min_x = float(pos_m[0]) - x_min
        if dist_min_x <= safe_zone:
            if dist_min_x <= min_clr:
                v_out[0] = max(v_out[0], 0.0)
            else:
                interp = (max_vel / decel) * (dist_min_x - min_clr)
                v_out[0] = max(v_out[0], -interp)

        dist_max_x = x_max - float(pos_m[0])
        if dist_max_x <= safe_zone:
            if dist_max_x <= min_clr:
                v_out[0] = min(v_out[0], 0.0)
            else:
                interp = (max_vel / decel) * (dist_max_x - min_clr)
                v_out[0] = min(v_out[0], interp)

        dist_min_y = float(pos_m[1]) - y_min
        if dist_min_y <= safe_zone:
            if dist_min_y <= min_clr:
                v_out[1] = max(v_out[1], 0.0)
            else:
                interp = (max_vel / decel) * (dist_min_y - min_clr)
                v_out[1] = max(v_out[1], -interp)

        dist_max_y = y_max - float(pos_m[1])
        if dist_max_y <= safe_zone:
            if dist_max_y <= min_clr:
                v_out[1] = min(v_out[1], 0.0)
            else:
                interp = (max_vel / decel) * (dist_max_y - min_clr)
                v_out[1] = min(v_out[1], interp)

        return v_out

    def predict(self, ball: RobotXY, striker: RobotXY) -> RobotXY:
        now = time.monotonic()
        ball_m = self.camera_to_world_ball(ball)
        striker_m = self.mcu_to_world_striker(striker)

        if self.prev_time is None or self.prev_ball_m is None or self.prev_striker_m is None:
            self.ball_vel_ema = np.zeros(2, dtype=np.float64)
            self.striker_vel_ema = np.zeros(2, dtype=np.float64)
        else:
            dt = max(1e-3, min(0.2, now - self.prev_time))
            raw_ball_vel = np.clip(
                (ball_m - self.prev_ball_m) / dt, -self.config.max_ball_vel, self.config.max_ball_vel
            )
            raw_striker_vel = np.clip(
                (striker_m - self.prev_striker_m) / dt,
                -self.config.motor_max_velocity,
                self.config.motor_max_velocity,
            )
            alpha = 0.4
            self.ball_vel_ema = alpha * raw_ball_vel + (1.0 - alpha) * self.ball_vel_ema
            self.striker_vel_ema = alpha * raw_striker_vel + (1.0 - alpha) * self.striker_vel_ema
            if float(np.linalg.norm(self.ball_vel_ema)) < 0.01:
                self.ball_vel_ema[:] = 0.0
            if float(np.linalg.norm(self.striker_vel_ema)) < 0.005:
                self.striker_vel_ema[:] = 0.0

        ball_vel = self.ball_vel_ema
        striker_vel = self.striker_vel_ema

        self.prev_ball_m = ball_m
        self.prev_striker_m = striker_m
        self.prev_time = now

        x_min, x_max = self.config.striker_x_limit
        y_min, y_max = self.config.striker_y_limit

        if not self.use_onnx:
            target_m = np.array(
                [
                    np.clip(ball_m[0], x_min, x_max),
                    np.clip(ball_m[1], y_min, y_max),
                ],
                dtype=np.float64,
            )
            return self.world_to_mcu_striker(target_m)

        obs = self._build_observation(
            own_pos=striker_m,
            own_vel=striker_vel,
            ball_pos=ball_m,
            ball_vel=ball_vel,
        )

        input_ = self.session.get_inputs()[0]
        output_ = self.session.get_outputs()[0]
        result = self.session.run([output_.name], {input_.name: obs[None]})
        action = np.array(
            [float(result[0][0][0]), float(result[0][0][1])],  # pyright: ignore[reportIndexIssue]
            dtype=np.float64,
        )

        v_target = np.clip(action, -1.0, 1.0) * self.config.motor_max_velocity
        dv = np.clip(v_target - self.prev_vel, -self.max_dv, self.max_dv)
        v_rate_limited = self.prev_vel + dv
        self.prev_vel = v_rate_limited

        v_cmd = self._apply_collision_avoidance(v_rate_limited, striker_m)
        base_pos_m = striker_m if self.cmd_pos_m is None else self.cmd_pos_m
        next_pos_m = np.array(
            [
                np.clip(base_pos_m[0] + v_cmd[0] * self.step_dt, x_min, x_max),
                np.clip(base_pos_m[1] + v_cmd[1] * self.step_dt, y_min, y_max),
            ],
            dtype=np.float64,
        )
        # Keep internal command position within 2.5cm of actual encoder feedback to prevent windup
        err = next_pos_m - striker_m
        err_norm = float(np.linalg.norm(err))
        max_lead = 0.025
        if err_norm > max_lead:
            next_pos_m = striker_m + err * (max_lead / err_norm)
        self.cmd_pos_m = next_pos_m
        return self.world_to_mcu_striker(next_pos_m)


if __name__ == "__main__":
    rx = Runtime(use_onnx=False)
    resp = rx.predict(RobotXY(), RobotXY())
    print(f"Predicted (no-onnx): x={resp.x}, y={resp.y}")
