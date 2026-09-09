"""Main module for Dartsnut hardware interface.

This module provides the Dartsnut class for interfacing with Dartsnut hardware,
including shared memory communication, dart position tracking, button state
monitoring, and data persistence.
"""
from __future__ import annotations

from multiprocessing import shared_memory, resource_tracker
import argparse
import sys
import json
import math
import time
import signal
import os
import ctypes
import ctypes.util
from typing import List, Dict, Any, Optional, Union
from ._input_handler import InputHandler, DartHit, ButtonStates, DartStates
from ._controller_broker import APP_BUTTONS, ControllerBrokerReader
from ._controller_input import DirectControllerReader

_libc_path = ctypes.util.find_library("c")
_libc = ctypes.CDLL(_libc_path, use_errno=True) if _libc_path else None
SEM_FAILED = ctypes.c_void_p(-1).value
if _libc is not None:
    _libc.sem_open.restype = ctypes.c_void_p
    _libc.sem_post.argtypes = [ctypes.c_void_p]
    _libc.sem_close.argtypes = [ctypes.c_void_p]

class Dartsnut:
    """Main interface for Dartsnut hardware.
    
    This class provides methods to interact with Dartsnut hardware including:
    - Reading dart positions from the board
    - Reading button states
    - Updating the display frame buffer
    - Managing persistent data storage
    - Event-based input handling via InputHandler
    
    Attributes:
        running: Boolean flag indicating if the application should continue running.
        widget_params: Dictionary of widget parameters parsed from command line.
        shm: Shared memory object for display communication.
        shm_pdo: Shared memory object for input data.
        shm_buffer: Buffer view of display shared memory.
        shm_pdo_buf: Buffer view of input shared memory.
        data_store_path: Path to the directory for data storage.
        data_store_file: Path to the JSON file for data storage.
        input_handler: InputHandler instance for event-based input handling.
    """
    
    def __init__(self) -> None:
        # Register the signal handler for SIGINT
        signal.signal(signal.SIGINT, self.sigint_handler)
        
        # prevent the shared memory from being tracked by resource_tracker
        self.remove_shm_from_resource_tracker()

        # running state
        self.running = True

        # parse the arguments
        parser = argparse.ArgumentParser(description="Dartsnut")
        parser.add_argument(
            "--params",
            type=str,
            default="{}",
            help="JSON string for widget parameters"
        )
        parser.add_argument(
            "--shm",
            type=str,
            default="pdishm",
            help="Shared memory name"
        )
        parser.add_argument(
            "--data-store",
            type=str,
            default=None,
            help="Path to data store directory (defaults to script directory)"
        )
        parser.add_argument(
            "--min-active-duration",
            type=float,
            default=None,
            help="Minimum coordinate active duration (seconds) before hit event"
        )
        parser.add_argument(
            "--idle-unblock-duration",
            type=float,
            default=None,
            help="Invalid-state duration (seconds) before blocked dart unblocks"
        )
        args = parser.parse_args()
        # load the parameters
        try:
            self.widget_params = json.loads(args.params)
        except json.JSONDecodeError as e:
            print(args.params)
            print(f"Error decoding JSON: {e}")
            sys.exit(1)
        # load the shared memory for display
        try:
            self.shm = shared_memory.SharedMemory(name=args.shm, create=False)
        except FileNotFoundError:
            print(f"Shared memory file '{args.shm}' not found.")
            sys.exit(1)
        # map the input shared memory
        try:
            self.shm_pdo = shared_memory.SharedMemory(name="pdoshm", create=False)
        except FileNotFoundError:
            print(f"Shared memory file 'pdoshm' not found.")
            sys.exit(1)
        self.shm_buffer = self.shm.buf
        self.shm_pdo_buf = self.shm_pdo.buf
        self._render_sem: Optional[ctypes.c_void_p] = None
        self._open_render_semaphore()
        
        # Initialize data store
        if args.data_store:
            self.data_store_path = args.data_store
        else:
            # Default to script directory
            try:
                script_dir = os.path.dirname(os.path.abspath(__file__))
                self.data_store_path = script_dir
            except NameError:
                # __file__ not available, fallback to current directory
                self.data_store_path = os.getcwd()
        
        # Create data store directory if it doesn't exist
        try:
            os.makedirs(self.data_store_path, exist_ok=True)
        except OSError as e:
            print(f"Warning: Could not create data store directory '{self.data_store_path}': {e}")
        
        # Set JSON file path
        self.data_store_file = os.path.join(self.data_store_path, "data.json")
        
        # Initialize input handler with optional timing overrides from widget params.
        self.input_handler = InputHandler(
            self,
            min_active_duration=args.min_active_duration,
            idle_unblock_duration=args.idle_unblock_duration,
        )
        self._controller_mode = os.environ.get("DARTSNUT_CONTROLLER_MODE", "auto").lower()
        if self._controller_mode not in ("auto", "broker", "direct", "off"):
            self._controller_mode = "auto"
        self._controller_broker = (
            ControllerBrokerReader() if self._controller_mode in ("auto", "broker") else None
        )
        self._controller_direct = (
            DirectControllerReader() if self._controller_mode in ("auto", "direct") else None
        )
        self._controller_cache = {}
        self._controller_cache_at = 0.0
        self._controller_handles = {}
        self._controller_event_cursors = {}
        self._controller_stale_after = 2.0
        self._gpio_event_last = None

    def _open_render_semaphore(self) -> None:
        """Open or create shared render semaphore for low-latency wakeups."""
        if _libc is None:
            return
        try:
            # sem_open(name, oflag, mode, value) - use O_CREAT to tolerate startup ordering.
            handle = _libc.sem_open(b"/pdishm_render_ready", os.O_CREAT, 0o666, 0)
            if handle and handle != SEM_FAILED:
                self._render_sem = ctypes.c_void_p(handle)
        except Exception:
            self._render_sem = None

    def _post_render_semaphore(self) -> None:
        """Signal matrix renderer that a fresh frame is ready."""
        if _libc is None or self._render_sem is None:
            return
        try:
            _libc.sem_post(self._render_sem)
        except Exception:
            pass

    def remove_shm_from_resource_tracker(self) -> None:
        """Monkey-patch multiprocessing.resource_tracker so SharedMemory won't be tracked.
        
        This is a workaround for a Python bug where SharedMemory objects are
        incorrectly tracked by the resource tracker, causing cleanup issues.
        
        More details at: https://bugs.python.org/issue38119
        """

        def fix_register(name, rtype):
            if rtype == "shared_memory":
                return
            return resource_tracker._resource_tracker.register(name, rtype)
        resource_tracker.register = fix_register

        def fix_unregister(name, rtype):
            if rtype == "shared_memory":
                return
            return resource_tracker._resource_tracker.unregister(name, rtype)
        resource_tracker.unregister = fix_unregister

        if "shared_memory" in resource_tracker._CLEANUP_FUNCS:
            del resource_tracker._CLEANUP_FUNCS["shared_memory"]

    def sigint_handler(self, signum: int, frame: Any) -> None:
        """Handle SIGINT signal (Ctrl+C).
        
        This function will be called when a SIGINT signal is received.
        Sets the running flag to False to allow graceful shutdown.
        
        Args:
            signum: Signal number (unused).
            frame: Current stack frame (unused).
        """
        self.running = False

    def update_frame_buffer(self, frame: Union[bytearray, Any]) -> bool:
        """Update the shared memory buffer with the given image or buffer.
        
        The frame can be either a bytearray or any object with a tobytes() method
        (such as PIL Image objects). The buffer must be in RGB888 format.
        
        Args:
            frame: Image data as bytearray or object with tobytes() method.
                Must be in RGB888 format.
        
        Returns:
            True if the frame buffer was successfully updated, False otherwise.
            Returns False if the display buffer is busy (status == 2) or in
            an invalid state.
        
        Raises:
            TypeError: If frame is not a bytearray and doesn't have a tobytes() method.
        """
        if isinstance(frame, bytearray):
            image_bytes = frame
        elif hasattr(frame, 'tobytes'):
            image_bytes = frame.tobytes()
        else:
            raise TypeError("frame must be a bytearray or have a 'tobytes' method")
        
        if (self.shm_buffer[0] == 2):
            return False
        elif (self.shm_buffer[0] == 1):
            self.shm_buffer[1:len(image_bytes)+1] = image_bytes
            self.shm_buffer[0] = 0
            self._post_render_semaphore()
            return True
        else:
            return False

    def close(self) -> None:
        """Release native resources held by this instance."""
        if _libc is not None and self._render_sem is not None:
            try:
                _libc.sem_close(self._render_sem)
            except Exception:
                pass
            self._render_sem = None
        if getattr(self, "_controller_broker", None) is not None:
            self._controller_broker.close()
            self._controller_broker = None
        if getattr(self, "_controller_direct", None) is not None:
            self._controller_direct.close()
            self._controller_direct = None

    def __del__(self) -> None:
        self.close()

    def get_darts(self) -> DartStates:
        """Get current dart positions from the hardware.
        
        Reads raw dart positions from shared memory and maps them to the
        display coordinate system (0-127 for both x and y). Invalid positions
        are represented as [-1, -1].
        
        Returns:
            List of 12 dart positions. Each position is a list [x, y] where:
                - x, y: Coordinates in range 0-127, or -1 if dart not present
                - Positions are mapped from hardware coordinates (1800-39800)
                  to display coordinates (0-127)
        """
        darts: DartStates = []
        buf = self.shm_pdo_buf
        for i in range(12):
            x = buf[i*4+1] + (buf[i*4+2] << 8)
            y = buf[i*4+3] + (buf[i*4+4] << 8)
            if (x != 0xffff) & (y != 0xffff):
                if (y <= 1800):
                    y_mapped = 0
                elif (y >= 39800):
                    y_mapped = 127
                else:
                    y_mapped = math.floor((y - 1800) / 299)
                
                if (x <= 1800):
                    x_mapped = 0
                elif (x >= 39800):
                    x_mapped = 127
                else:
                    x_mapped = math.floor((x - 1800) / 299)
                darts.append([x_mapped, y_mapped])
            else:
                darts.append([-1, -1])
        return darts

    def get_gpio_buttons(self) -> ButtonStates:
        """Get current button states from the hardware.
        
        Reads button states from shared memory with debouncing (30ms delay).
        This method returns the current state of all buttons, not just events.
        For event-based button detection (only True on press), use get_button_events().
        
        Returns:
            Dictionary mapping button names to their current pressed state:
                - "btn_a": Button A state
                - "btn_b": Button B state
                - "btn_up": Up button state
                - "btn_right": Right button state
                - "btn_left": Left button state
                - "btn_down": Down button state
                - "btn_home": Home button state
                - "btn_reserved": Reserved button state
        """
        buttons: ButtonStates = {
            "btn_a": bool(self.shm_pdo_buf[0] & 1),
            "btn_b": bool(self.shm_pdo_buf[0] & 2),
            "btn_up": bool(self.shm_pdo_buf[0] & 4),
            "btn_right": bool(self.shm_pdo_buf[0] & 8),
            "btn_left": bool(self.shm_pdo_buf[0] & 16),
            "btn_down": bool(self.shm_pdo_buf[0] & 32),
            "btn_home": bool(self.shm_pdo_buf[0] & 64),
            "btn_reserved" : bool(self.shm_pdo_buf[0] & 128),
        }
        if not hasattr(self, "_button_states"):
            self._button_states = {k: False for k in buttons}
            self._button_last = {k: False for k in buttons}
            self._button_times = {k: 0 for k in buttons}
            self._debounce_delay = 0.03  # 30 ms debounce

        now = time.time()
        for k in buttons:
            if buttons[k] != self._button_last[k]:
                self._button_times[k] = now
                self._button_last[k] = buttons[k]
            if now - self._button_times[k] >= self._debounce_delay:
                self._button_states[k] = buttons[k]
            buttons[k] = self._button_states[k]
        return buttons

    def get_buttons(self) -> ButtonStates:
        """Return debounced GPIO and merged external-controller levels."""
        buttons = self.get_gpio_buttons()
        controller_states = self._read_controller_states()
        hide_home = os.environ.get("DARTSNUT_CONTROLLER_ROLE", "game") == "game"
        for state in controller_states.values():
            for name, value in state.get("buttons", {}).items():
                if hide_home and name == "btn_home":
                    continue
                buttons[name] = bool(buttons.get(name, False) or value)
        return buttons

    def _read_controller_states(self) -> Dict[str, dict]:
        now = time.monotonic()
        if now - self._controller_cache_at < 0.005:
            return self._controller_cache
        states = {}
        if self._controller_broker is not None:
            states = self._controller_broker.read()
            if (
                not states
                and self._controller_mode == "auto"
                and self._controller_broker.shm is None
            ):
                if self._controller_direct is None:
                    self._controller_direct = DirectControllerReader()
                states = self._controller_direct.poll()
        elif self._controller_direct is not None:
            states = self._controller_direct.poll()
        self._controller_cache = states
        self._controller_cache_at = now
        return states

    def get_controllers(self) -> List[Any]:
        """Return handles for currently connected external controllers."""
        states = self._read_controller_states()
        handles = []
        for controller_id, state in states.items():
            public_id = str(state.get("id") or controller_id)
            handle = self._controller_handles.get(public_id)
            if handle is None:
                handle = ControllerHandle(self, public_id)
                self._controller_handles[public_id] = handle
            handles.append(handle)
        return handles

    def _controller_state(self, controller_id: str) -> Optional[dict]:
        states = self._read_controller_states()
        state = states.get(controller_id)
        if state is not None:
            return state
        return next(
            (candidate for candidate in states.values()
             if str(candidate.get("id")) == controller_id),
            None,
        )

    def _controller_events(self, controller_id: str, stream: str = "handle") -> ButtonStates:
        state = self._controller_state(controller_id)
        result = {name: False for name in APP_BUTTONS}
        if state is None:
            return result
        counts = state.get("press_counts", {})
        cursor_key = (stream, controller_id)
        generation = state.get("generation")
        cursor_entry = self._controller_event_cursors.get(cursor_key)
        if cursor_entry is None or cursor_entry[0] != generation:
            self._controller_event_cursors[cursor_key] = (
                generation,
                {name: int(counts.get(name, 0)) for name in APP_BUTTONS},
            )
            return result
        cursor = cursor_entry[1]
        for name in APP_BUTTONS:
            current = int(counts.get(name, 0))
            result[name] = current > int(cursor.get(name, 0))
            cursor[name] = current
        return result

    def set_brightness(self, brightness: int) -> None:
        """Set the display brightness.
        
        Args:
            brightness: Brightness level between 10 and 100 (inclusive).
                Values outside this range are ignored.
        """
        if (10 <= brightness <= 100):
            self.shm_pdo_buf[49] = brightness

    def set_value(self, key: str, value: Any) -> None:
        """Set a key-value pair in the data store.
        
        The value is stored in a JSON file atomically (using a temporary file
        and rename operation) to prevent corruption during writes.
        
        Args:
            key: The key to store the value under.
            Must be a valid JSON key (string).
            value: Any JSON-serializable value (dict, list, str, int, float, bool, None).
        
        Raises:
            IOError: If the data store file cannot be written.
        """
        # Load existing data
        data = {}
        if os.path.exists(self.data_store_file):
            try:
                with open(self.data_store_file, 'r') as f:
                    data = json.load(f)
            except (json.JSONDecodeError, IOError) as e:
                # If file is corrupted, start with empty dict
                print(f"Warning: Could not read data store file: {e}")
                data = {}
        
        # Update the key-value pair
        data[key] = value
        
        # Write atomically (write to temp file, then rename)
        temp_file = self.data_store_file + '.tmp'
        try:
            with open(temp_file, 'w') as f:
                json.dump(data, f, indent=2)
            # Atomic rename
            os.replace(temp_file, self.data_store_file)
        except (IOError, OSError) as e:
            # Clean up temp file if it exists
            if os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except OSError:
                    pass
            raise IOError(f"Could not write to data store file: {e}")

    def get_value(self, key: str, default: Optional[Any] = None) -> Any:
        """Get a value from the data store.
        
        Args:
            key: The key to retrieve.
            default: The default value to return if key doesn't exist.
                Defaults to None.
        
        Returns:
            The value associated with the key, or default if key doesn't exist
            or if the data store file cannot be read.
        """
        if not os.path.exists(self.data_store_file):
            return default
        
        try:
            with open(self.data_store_file, 'r') as f:
                data = json.load(f)
            return data.get(key, default)
        except (json.JSONDecodeError, IOError) as e:
            print(f"Warning: Could not read data store file: {e}")
            return default

    def get_dart_hits(self) -> List[DartHit]:
        """Get dart hits from the hardware - event-based detection.
        
        This method only registers dart hits when a dart transitions from an
        invalid state ([-1, -1] or [0, 0]) to a valid position [x, y]. Once a
        dart hit is detected, that dart index is blocked to prevent duplicate
        events. The dart will be unblocked after 0.5 seconds of receiving invalid state.
        
        Returns:
            List of tuples (dart_index, x, y) for new dart hits detected
            since the last call. Each tuple contains:
                - dart_index: Integer from 0-11 identifying the dart
                - x: X coordinate (0-127)
                - y: Y coordinate (0-127)
        """
        return self.input_handler.get_dart_hits()

    def get_active_darts(self) -> List[DartHit]:
        """Get all currently active darts on the board.
        
        This method reports ALL active darts regardless of blocking state.
        Blocking only affects get_dart_hits(), not get_active_darts().
        This is useful for registration and continuous tracking where you need
        to see all darts on the board. The blocking timers are still updated
        to allow unblocking of previously blocked darts.
        
        Returns:
            List of tuples (dart_index, x, y) for all active darts currently
            on the board. Each tuple contains:
                - dart_index: Integer from 0-11 identifying the dart
                - x: X coordinate (0-127)
                - y: Y coordinate (0-127)
        """
        return self.input_handler.get_active_darts()

    def reset_blocking_state(self) -> None:
        """Reset the dart index blocking state.
        
        Clears all blocked dart indices and idle timers. This allows all
        dart indices to be eligible for event detection again.
        """
        self.input_handler.reset_blocking_state()

    def get_button_events(self) -> ButtonStates:
        """Get button states from the hardware - event-based detection.
        
        This method returns button states that are True only when a button
        transitions from not pressed to pressed. This provides event-based
        button detection rather than continuous state polling.
        
        Returns:
            Dictionary mapping button names to boolean values. Only buttons
            that have just been pressed (transitioned from False to True)
            will have True values. All other buttons will be False.
            Button names: "btn_a", "btn_b", "btn_up", "btn_right", "btn_left",
            "btn_down", "btn_home", "btn_reserved".
        """
        # InputHandler normally samples ``engine.get_buttons()``.  That would
        # recurse through our merged controller API, so sample the GPIO ABI
        # directly for the legacy event stream and keep its own edge cursor.
        gpio = self.get_gpio_buttons()
        if self._gpio_event_last is None:
            self._gpio_event_last = dict(gpio)
            result = {name: bool(value) for name, value in gpio.items()}
        else:
            result = {
                name: bool(value and not self._gpio_event_last.get(name, False))
                for name, value in gpio.items()
            }
            self._gpio_event_last = dict(gpio)
        merged_events = {name: False for name in result}
        for controller_id in self._read_controller_states():
            events = self._controller_events(controller_id, stream="merged")
            for name, value in events.items():
                if name == "btn_home" and os.environ.get("DARTSNUT_CONTROLLER_ROLE", "game") == "game":
                    continue
                merged_events[name] = merged_events.get(name, False) or value
        for name, value in merged_events.items():
            result[name] = result.get(name, False) or value
        return result


class ControllerHandle:
    """Stable per-controller view returned by :meth:`Dartsnut.get_controllers`."""

    def __init__(self, owner: Dartsnut, controller_id: str) -> None:
        self._owner = owner
        self.id = controller_id

    @property
    def connected(self) -> bool:
        return self._owner._controller_state(self.id) is not None

    def get_buttons(self) -> ButtonStates:
        state = self._owner._controller_state(self.id)
        buttons = dict(state.get("buttons", {})) if state else {name: False for name in APP_BUTTONS}
        if os.environ.get("DARTSNUT_CONTROLLER_ROLE", "game") == "game":
            buttons["btn_home"] = False
        return buttons

    def get_button_events(self) -> ButtonStates:
        events = self._owner._controller_events(self.id)
        if (
            os.environ.get("DARTSNUT_CONTROLLER_ROLE", "game") == "game"
            and "btn_home" in events
        ):
            events["btn_home"] = False
        return events

    def get_controller_axes(self) -> Dict[str, float]:
        state = self._owner._controller_state(self.id)
        return dict(state.get("axes", {"x": 0.0, "y": 0.0})) if state else {"x": 0.0, "y": 0.0}
