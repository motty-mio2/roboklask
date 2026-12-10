import os
from pathlib import Path

from pydantic_settings import BaseSettings


def get_config_dir() -> Path:
    """Get the configuration directory path."""
    return Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config")) / "roboklask"


def get_data_dir() -> Path:
    """Get the data directory path."""
    return Path(os.getenv("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "roboklask"


def is_in_docker() -> bool:
    """Check if running inside a Docker container by checking /.dockerenv."""
    return Path("/.dockerenv").exists()


def get_default_model_path() -> Path:
    """Get the default model path depending on the execution environment.

    - Inside Docker: assets/model.onnx relative to working directory.
    - Native environment: ../assets/model.onnx relative to main.py.
    """
    if is_in_docker():
        return Path("assets/model.onnx")

    # In native environment, main.py is in python/ (parents[2] of this file)
    main_py_dir = Path(__file__).resolve().parents[2]
    return (main_py_dir / ".." / "assets" / "model.onnx").resolve()


class Config(BaseSettings):
    """Configuration settings for the application."""

    model_path: Path = get_default_model_path()

    # Control & motor parameters (synced with klask_mujoco & motor_config.h: 6.0 rev/s, 10.0 rev/s^2)
    inference_hz: float = 30.0
    motor_max_velocity: float = 0.14
    motor_max_accel: float = 0.23
    collision_avoidance_decel_dist: float = 0.09
    collision_avoidance_min_clearance: float = 0.0075 * 1.8
    peg_radius: float = 0.0075
    max_ball_vel: float = 5.0

    # Physical board & striker bounds [m] (origin at board center, +X=right, +Y=opponent)
    board_x_half: float = 0.1585
    board_y_half: float = 0.210
    striker_x_limit: tuple[float, float] = (-0.1511, 0.1511)
    striker_y_limit: tuple[float, float] = (-0.2026, -0.0074)
    own_goal: tuple[float, float] = (0.0, -0.174)
    opponent_goal: tuple[float, float] = (0.0, 0.174)

    # MCU coordinate mapping (confirmed from physical testCorners: y=0 is front/center, y=1 is back/goal)
    mcu_flip_x: bool = False
    mcu_y_front_is_zero: bool = True

    # Camera (klask_vision Zenoh "ball") coordinate mapping to canonical board coordinates
    # klask_vision outputs ball.x in [0.0, 1.0] and ball.y in [-1.0, 1.0] (-1=our side, +1=opp side)
    ball_swap_xy: bool = False
    ball_flip_x: bool = False
    ball_flip_y: bool = False
    ball_x_zero_to_one: bool = True
    ball_y_zero_to_one: bool = False


class SerialConfig(Config):
    """Configuration settings specific to the SerialDriver."""

    serial_port: str = "/dev/ttyUSB0"
    baudrate: int = 115200


class ZenohConfig(Config):
    zenoh_peers: str = "tcp/"
