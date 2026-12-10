"""Visonic Protocol Base."""

# ruff: noqa: BLE001

import asyncio
import copy
import inspect
import logging
import traceback
from abc import abstractmethod
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from .py_abstract_classes import AlPanelInterface
from .py_checksum import MyChecksumCalc
from .py_const import (
    CRC_ERROR_PERIOD,
    DEFAULT_DL_CODE,
    LIBRARY_VERSION,
    MAX_CRC_ERROR,
    MAX_PARTITIONS,
    OBFUS,
    PACKET_MAX_SIZE,
    SAME_PACKET_ERROR,
    TEXT_PROTOCOL_VERSION,
    DebugLevel,
)
from .py_device import AlGenericDevice
from .py_enum import (
    AlCondition,
    AlPanelMode,
    AlTerminationType,
    B0SubType,
    MessagePriority,
    Packet,
    Receive,
    Send,
)
from .py_partition_state import PartitionStateClass
from .py_recovery import Recovery, RecoveryState
from .py_sensor import AlSensorDevice
from .py_switch import AlSwitchDevice
from .py_types import AlPanelEventData
from .py_types_receiving import ChecksumType, PanelCallBack, pmReceiveMsg
from .py_types_sending import PriorityQueueWithPeek, VisonicListEntry, pmSendMsg
from .py_utils import get_local_time, get_utc_time, hexify, to_string

log = logging.getLogger(__name__)

SEND_QUEUE_WARNING_DEPTH = 100
SEND_QUEUE_WARNING_AGE = 30.0
SEND_QUEUE_WARNING_INTERVAL = 60.0


class vloggerclass:
    """Virtual Logger Class that adds file name, line number and function name to log messages."""
    def __init__(self, loggy: logging.Logger, panel_id: int = -1, detail: bool = False) -> None:
        """Initialize the vloggerclass."""
        self.detail = detail
        self.loggy = loggy
        if panel_id >= 0:
            self.panel_id_str = f"P{panel_id} "
        else:
            self.panel_id_str = ""

    def _create_prefix(self) -> str:
        cf = inspect.currentframe()
        if cf is None:
            return ""
        previous_frame = cf.f_back.f_back if cf.f_back is not None else cf.f_back
        if previous_frame is None:
            return ""
        (
            _filepath,
            line_number,
            function,
            _lines,
            _index,
        ) = inspect.getframeinfo(previous_frame)
        #filename = filepath[filepath.rfind('/')+1:]
        return f"{line_number:<5} " + (f"{function:<30} " if self.detail else "")

    def debug(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """Debug log message with file name, line number and function name."""
        try:
            prefix = self.panel_id_str + self._create_prefix()
            self.loggy.debug("%s%s", prefix, msg, *args, **kwargs)
        except TypeError as ex:
            self.loggy.error("[vloggerclass] Formatting TypeError: %s", ex)

    def info(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """Info log message with file name, line number and function name."""
        try:
            prefix = self.panel_id_str + self._create_prefix()
            self.loggy.info("%s%s", prefix, msg, *args, **kwargs)
        except TypeError as ex:
            self.loggy.error("[vloggerclass] Formatting TypeError: %s", ex)

    def warning(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """Warning log message with file name, line number and function name."""
        try:
            prefix = self.panel_id_str + self._create_prefix()
            self.loggy.warning("%s%s", prefix, msg, *args, **kwargs)
        except TypeError as ex:
            self.loggy.error("[vloggerclass] Formatting TypeError: %s", ex)

    def error(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """Error log message with file name, line number and function name."""
        try:
            prefix = self.panel_id_str + self._create_prefix()
            self.loggy.error("%s%s", prefix, msg, *args, **kwargs)
        except TypeError as ex:
            self.loggy.error("[vloggerclass] Formatting TypeError: %s", ex)

#log = vloggerclass(mylog, 0, False)

# This class handles the detailed low level interface to the panel.
#    It sends the messages
#    It builds and received messages from the raw byte stream and coordinates the acknowledges back to the panel
#    It checks CRC for received messages and creates CRC for sent messages
#    It coordinates the downloading of the EPROM (but doesn't decode the data here)
#    It manages the communication connection
class ProtocolBase(AlPanelInterface, MyChecksumCalc):
    """Manage low level Visonic protocol."""

    power_link_bridge_connected: bool
    b0_wanted: set[int | B0SubType]
    b0_waiting: set[int | B0SubType]

    log.debug(f"Initialising Protocol - {TEXT_PROTOCOL_VERSION} {LIBRARY_VERSION}")

    def __init__(self, loop: asyncio.AbstractEventLoop, force_standard_mode : bool, disable_all_commands : bool, download_code : str | None, user_code_slot: int, logger: logging.Logger | None = None) -> None:
        """Initialize class."""
        super().__init__(logger = logger)

        ####################################
        # Variables that do not get reset  #
        ####################################

        if loop:
            self.loop = loop
            log.debug("Establishing Protocol - Using Home Assistant Loop")
        else:
            self.loop = asyncio.get_event_loop()
            log.debug("Establishing Protocol - Using Asyncio Event Loop")

        if logger is not None:
            self.log = logger

        #self.log = vloggerclass(panel_id=panel_id)
        self.suspend_all_operations = False

        # Set these from the panel config dictionary (that may not have all settings in)
        self.force_standard_mode : bool = force_standard_mode        # INTERFACE : Get user variable from HA to force standard mode or try for PowerLink
        self.disable_all_commands : bool = disable_all_commands       # INTERFACE : Get user variable from HA to allow or disable all commands to the panel

        self.download_code_user_set: bool = False
        self.download_code: str = DEFAULT_DL_CODE
        if isinstance(download_code, str) and len(download_code) == 4:
            self.download_code = download_code
            if not OBFUS:
                log.debug(f"[Settings] Download Code set by user to {self.download_code}")
            self.download_code_user_set = True

        self.user_code_slot: int = int(user_code_slot)

        # If disable all commands then force standard is set to True
        if self.disable_all_commands:
            self.force_standard_mode = True

        self.investigation_enable = False
        self._recovery = Recovery()
        self._recovery_deadline: asyncio.TimerHandle | None = None
        self._recovery_last_progress = 0.0

        self._b0_pending_requests: dict[int, float] = {}

        # By the time we get here there are 3 combinations of self.disable_all_commands and self.force_standard_mode
        #     Both are False --> Try to get to Powerlink
        #     self.force_standard_mode is True --> Force Standard Mode, the panel can still be armed and disarmed
        #     self.force_standard_mode and self.disable_all_commands are True --> The integration interacts with the panel but commands such as arm/disarm/log/bypass are not allowed
        # The if statement above ensure these are the only supported combinations.
        log.debug(f"[Settings] ForceStandard = {self.force_standard_mode}     DisableAllCommands = {self.disable_all_commands}")

    @abstractmethod
    def _process_received_packet(self, packet : bytearray, process_ab : bool, process_normal_data : bool, process_b0 : bool, process_download : bool) -> bool:
        """Process a received packet."""
        # Forward reference the packet handler function as abstract, it must be implemented

    def _reset_full(self) -> None:
        """Reset all non-permanent variables."""
        # set the event callback handlers to None
        self.on_panel_change_handler: Callable[[AlCondition, dict[str, Any] | None], None] | None = None
        self.on_panel_communication_handler: Callable[[], None] | None = None
        self.on_new_sensor_handler: Callable[[bool, AlSensorDevice], None] | None = None
        self.on_new_switch_handler: Callable[[bool, AlSwitchDevice], None] | None = None
        self.on_new_device_handler: Callable[[bool, AlGenericDevice], None] | None = None
        self.on_problem_handler: Callable[[AlTerminationType], None] | None = None
        self.on_panel_log_handler: Callable[..., None] | None = None
        # Global Variables that define the overall panel status
        self.panel_mode: AlPanelMode = AlPanelMode.UNKNOWN
        # A queue of messages to send (i.e. VisonicListEntry)
        # The SendQueue is set up as a PriorityQueue and needs a < function implementing in VisonicListEntry based on time, oldest < newest
        # By doing this it's like having many queues in one, each one date ordered oldest first
        # 0 < 1 so 0 is the high priority queue
        # So when get is called it looks at the highest priority queue first and if nothing then looks at the next priority queue etc
        # So urgent tagged messages get sent to the panel asap, like arm, disarm etc
        self._send_queue = PriorityQueueWithPeek()
        self._send_queue_last_warning: float | None = None
        self._send_queue_warning_active = False
        # Timestamp of the last received data from the panel. If this remains set to none then we have a comms problem
        #   Override to None from what _reset_connection sets it to
        self._last_recv_time_panel_data : datetime | None = None
        self._first_cmd_sent : bool = False
        self._last_packet : bytearray | None = None
        self._last_packet_counter : int = 0
        self._reset_watchdog_timeout()
        self.pm_download_mode = False

    def _reset_connection(self) -> None:
        """Reset the variables needed to make a new connection."""
        self._cancel_recovery_deadline()
        self._recovery = Recovery()
        self.panel_mode = AlPanelMode.STARTING
        # Whether its a powermax or powermaster
        self.power_master : bool | None = None                    # Set to None to represent unknown until we know True or False
        # Define model type to be unknown

        # partition related data
        self.partition_state: list[PartitionStateClass] = [PartitionStateClass(self.loop) for _ in range(MAX_PARTITIONS)]
        self.partitions_enabled = False
        self.partitions_in_use :set[int] = {0}           # this is a set so no repetitions allowed

        self.enable_b0_receive_processing : bool = False
        self.last_panel_event: AlPanelEventData | None = None
        self.panel_event_data : list[AlPanelEventData] = []
        self._last_recv_time_panel_data = get_utc_time()    # Do not set to None
        self._crc_error_count = 0              # The CRC Error Count for Received Messages
        # This is the time stamp of the CRC error
        self._first_crc_error_time = get_utc_time() - timedelta(seconds=1)    # take off 1 second so the first command goes through immediately
        # This is the time stamp of the last Send
        self._last_packet = None
        self._last_packet_counter = 0
        self._reset_message_data()

    def _shutdown(self) -> None:
        """Shutdown the connection to the panel."""
        self._cancel_recovery_deadline()
        # Set that the transport connection to the panel is invalid.
        for p in self.partition_state:
            p.shutdown_operation()
        self.panel_mode = AlPanelMode.STOPPED

    # This is used for debugging from command line
    def set_logger(self, loggy: logging.Logger) -> None:
        """Set the logger."""
        self.log = loggy

    def send_panel_event_data(self) -> bool:
        """Send panel event data."""
        retval = False
        for ped in self.panel_event_data:
            retval = True
            a = ped.as_dict()
            #log.debug(f"[PanelUpdate] ped = {ped}  event data = {a}")
            self.send_panel_update(AlCondition.PANEL_UPDATE, a)
        self.panel_event_data = [] # empty the list
        return retval

    def add_panel_event_data(self, ped: AlPanelEventData) -> None:
        """Add panel event data."""
        if self.last_panel_event is not None and self.last_panel_event == ped:
            # log.info(f"[add_panel_event_data] Not adding {ped} as matches last time {self.last_panel_event}")
            return
        #log.debug(f"[add_panel_event_data] {ped}")
        ped.time = get_local_time()
        self.panel_event_data.append(ped)
        self.last_panel_event = copy.deepcopy(ped)

    def send_panel_update(self, ev: AlCondition, d: dict[str, Any] | None = None) -> None:
        """Send panel update."""
        if self.on_panel_change_handler is not None:
            self.on_panel_change_handler(ev, d)

    # Set the on_problem callback handlers
    def on_problem(self, fn: Callable[[AlTerminationType], None]) -> None:             # on_problem ( exception or string or None )
        """On Problem Callback Setter."""
        self.on_problem_handler = fn

    # Set the on_new_sensor callback handlers
    def on_new_sensor(self, fn: Callable[[bool, AlSensorDevice], None]) -> None:             # on_new_sensor ( device: AlSensorDevice )
        """On New Sensor Callback Setter."""
        self.on_new_sensor_handler = fn

    # Set the on_new_switch callback handlers
    def on_new_switch(self, fn: Callable[[bool, AlSwitchDevice], None]) -> None:             # on_new_switch ( sensor: AlSwitchDevice )
        """On New Switch Callback Setter."""
        self.on_new_switch_handler = fn

    # Set the on_new_sensor callback handlers
    def on_new_device(self, fn: Callable[[bool, AlGenericDevice], None]) -> None:             # on_new_device ( device: AlGenericDevice )
        """On New Device Callback Setter."""
        self.on_new_device_handler = fn

    # Set the on_panel_event_log callback handlers
    def on_panel_event_log(self, fn: Callable[..., None]) -> None:
        """On Panel Log Callback Setter."""
        self.on_panel_log_handler = fn

    # Set the onPanelEvent callback handlers
    def on_panel_change(self, fn: Callable[[AlCondition, dict[str, Any] | None], None]) -> None:             # on_panel_change ( datadictionary: dict )
        """On Panel Change Callback Setter."""
        self.on_panel_change_handler = fn

    def on_panel_communication(self, fn: Callable[[], None]) -> None:
        """Set the callback for the first validated packet in each session."""
        self.on_panel_communication_handler = fn

    def is_power_master(self) -> bool:
        """Are we connected to a PowerMaster panel?"""
        return self.power_master is not None and self.power_master # PowerMaster models

    # when the connection has problems then call the on_problem when available
    def _report_problem(self, termination : AlTerminationType) -> None:
        """Log when connection is closed, if needed call callback."""
        if self._recovery.silent and termination not in (AlTerminationType.FLOOD_RECOVERY_COMPLETE, AlTerminationType.FLOOD_RECOVERY_FAILED):
            return
        if self.suspend_all_operations:
            log.debug("[_report_problem] Operations Already Suspended. Please recreate connection")
            return
        log.debug(f"[_report_problem] Problem due to {termination.name}")
        # Set mode to Stopped just in case the handler uses it, leave all other variables as they are
        self.panel_mode = AlPanelMode.STOPPED
        if self.on_problem_handler:
            self.on_problem_handler(termination)

    def _is_send_queue_empty(self, priority : MessagePriority | None = None) -> bool:
        """Is the send message queue empty (at the given priority level)."""
        sq_empty = self._send_queue.empty()
        if priority is None or sq_empty:
            return sq_empty
        # Here when the queue is not empty and priority is set to something
        item_priority, _ = self._send_queue.peek_nowait()
        return item_priority > priority

    def _on_main_loop(self) -> bool:
        """Are we on the main event loop or a sync loop."""
        try:
            return asyncio.get_running_loop() is self.loop
        except RuntimeError:
            return False

    def _send_queue_put_nowait(self, item : tuple[int, VisonicListEntry]) -> None:
        if not self._on_main_loop():
            self.loop.call_soon_threadsafe(self._send_queue_put_nowait, item)
            return
        if self.suspend_all_operations or self._recovery.silent:
            return
        if (
            self.panel_mode == AlPanelMode.STARTING
            and item[0] > MessagePriority.ACK
            and item[1].command in (
                pmSendMsg[Send.EXIT], pmSendMsg[Send.STOP], pmSendMsg[Send.INIT],
                pmSendMsg[Send.PANEL_DETAILS],
            )
        ):
            # Share ACK ordering so incoming traffic cannot starve the handshake.
            item = (int(MessagePriority.ACK), item[1])
        if item[1].queued_at is None:
            item[1].queued_at = self.loop.time()
        self._send_queue.put_nowait(item)

    @property
    def recovery_in_progress(self) -> bool:
        """Whether commands are blocked by bounded flood recovery."""
        return self._recovery.silent

    @property
    def recovery_listening(self) -> bool:
        """Whether an unexpected transport loss must terminate the quiet attempt."""
        return self._recovery.state == RecoveryState.SILENT

    def _cancel_recovery_deadline(self) -> None:
        if self._recovery_deadline is not None:
            self._recovery_deadline.cancel()
            self._recovery_deadline = None

    def _recovery_deadline_reached(self) -> None:
        if self._recovery.state == RecoveryState.SILENT:
            self._recovery.state = RecoveryState.FAILED
            self._advance_recovery()

    def _recovery_eligible(self) -> bool:
        return not (
            self.suspend_all_operations or self.disable_all_commands
            or not self.is_power_master() or self.panel_mode != AlPanelMode.POWERLINK
            or self.power_link_bridge_connected or self.pm_download_mode
        )

    def _check_automatic_recovery(self) -> None:
        if (
            not self._recovery.silent and self._recovery_eligible()
            and self._recovery.flooding(self.loop.time())
        ):
            self._start_recovery()

    def _start_recovery(self) -> None:
        if not self._recovery_eligible():
            return
        user_reply_pending = (
            self.pm_expected_response and self.pm_last_sent_message is not None
            and self.pm_last_sent_message.command in (pmSendMsg[Send.ARM], pmSendMsg[Send.BYPASSEN], pmSendMsg[Send.BYPASSDI])
        )
        if user_reply_pending or not self._is_send_queue_empty(MessagePriority.IMMEDIATE):
            return
        if not self._recovery.start(self.loop.time()):
            return
        assert self._recovery.started_at is not None
        self._recovery_deadline = self.loop.call_at(
            self._recovery.started_at + Recovery.MAX_SILENCE,
            self._recovery_deadline_reached,
        )
        self._clear_receive_response_list()
        self._empty_send_queue(MessagePriority.DELETE_ALL)
        self.b0_wanted.clear()
        self.b0_waiting.clear()
        self._b0_pending_requests.clear()
        log.warning("Automatic RECOVERY triggered: sustained status flood across three 10-second windows")
        log.warning("RECOVERY silence started: all writes blocked, receiving continues; minimum 120s, deadline 180s")

    def _advance_recovery(self) -> None:
        state = self._recovery.tick(self.loop.time())
        if state in (RecoveryState.RESUMING, RecoveryState.FAILED):
            termination = (
                AlTerminationType.FLOOD_RECOVERY_COMPLETE if state == RecoveryState.RESUMING
                else AlTerminationType.FLOOD_RECOVERY_FAILED
            )
            if state == RecoveryState.FAILED:
                log.error(
                    "RECOVERY failed: traffic did not settle within 180 seconds; "
                    "stopping the current connection"
                )
            else:
                log.warning("RECOVERY traffic settled after silence; requesting fresh connection state")
            self._shutdown()
            try:
                self._report_problem(termination)
            finally:
                self.suspend_all_operations = True
            return
        now = self.loop.time()
        if now - self._recovery_last_progress >= 30:
            assert self._recovery.started_at is not None
            self._recovery_last_progress = now
            log.info("RECOVERY receiving only: %.1fs of 180s", now - self._recovery.started_at)

    def _monitor_send_queue(self) -> None:
        """Report sustained queue pressure without changing connection state."""
        if self.suspend_all_operations or self._recovery.silent:
            return
        now = self.loop.time()
        depth = self._send_queue.qsize()
        age = self._send_queue.oldest_age(now)
        if depth < SEND_QUEUE_WARNING_DEPTH and age < SEND_QUEUE_WARNING_AGE:
            if self._send_queue_warning_active:
                log.info("Send queue recovered: depth=%d, oldest queued message=%.1fs", depth, age)
                self._send_queue_warning_active = False
            return
        if self._send_queue_last_warning is None or now - self._send_queue_last_warning >= SEND_QUEUE_WARNING_INTERVAL:
            log.warning("Send queue backlog: depth=%d, oldest queued message=%.1fs", depth, age)
            self._send_queue_last_warning = now
            self._send_queue_warning_active = True


    # Clear the send queue and reset the associated parameters
    def _empty_send_queue(self, priority : MessagePriority) -> None:
        """Clear the List by priority level, preventing any retry causing issue."""
        ############## This must be executed on the main loop ###############
        #log.debug(f"[_empty_send_queue]    enter {self._send_queue.qsize()}")
        other = PriorityQueueWithPeek()
        # move it to other
        while not self._send_queue.empty():
            other.put_nowait(self._send_queue.get_nowait())

        # move back the higher priority items
        while not other.empty():
            v = other.get_nowait() # return a tuple (priority, VisonicListEntry)
            if v[0] <= int(priority):
                self._send_queue_put_nowait(v)

        #log.debug(f"[_empty_send_queue]    exit {self._send_queue.qsize()}")

    def _clear_receive_response_list(self) -> None:
        self.pm_last_sent_message: VisonicListEntry | None = None
        self.pm_expected_response: set[Receive] = set()

    # This function needs to be called within the timeout to reset the timer period
    def _reset_watchdog_timeout(self) -> None:
        """Reset the watchdog timeout."""
        self._watchdog_counter = 0

    def _reset_message_data(self) -> None:
        """Reset message data ready to receive the next message from the panel."""
        # clear our buffer again so we can receive a new packet.
        self.receive_data = bytearray(b"")  # messages should never be longer than PACKET_MAX_SIZE
        # Reset control variables ready for next time
        self.pm_current_pdu = pmReceiveMsg[Receive(0)]
        self.pm_incoming_pdu_len = 0
        self.pm_flexible_length = 0

    # Process any received bytes (in data as a bytearray | bytes)
    def data_received(self, data: bytearray | bytes) -> None:
        """Add incoming data to receive_data."""
        data = bytearray(data)
        if self.suspend_all_operations:
            return
        if not self._first_cmd_sent:
            log.warning(f"[data receiver] Ignoring received data as first command not sent.  Received data: {to_string(data)}")
            return
        #log.debug(f"[data receiver] received data: {to_string(data)}")

        timenow = get_utc_time()
        assert self._last_recv_time_panel_data is not None
        interval = timenow - self._last_recv_time_panel_data
        if interval >= timedelta(seconds=2) and len(self.receive_data) > 0:
            # If the last block of received data was 2 or more seconds ago
            #    and we're in the middle of a message. then assume a problem and reset
            log.warning(f"[data receiver] Warning : Construction of incoming data incomplete - Message = {to_string(self.receive_data)}")
            self._reset_message_data()
        self._last_recv_time_panel_data = timenow
        try:
            #log.warning(f"[data receiver] data is {to_string(data)}")
            for databyte in data:
                # process a single byte at a time
                self._handle_received_byte(databyte)
        except Exception as ex:
            tb_str = "".join(traceback.format_exception(type(ex), ex, ex.__traceback__))
            log.error("[Data Received] Processing, caused an exception\n%s", tb_str)

    # Process one received byte at a time to build up the received PDU (Protocol Description Unit)
    #       self.pm_incoming_pdu_len is only used in this function
    #       self._crc_error_count is only used in this function
    #       self.pm_current_pdu is only used in this function
    def _handle_received_byte(self, data : int) -> None:
        """Process a single byte as incoming data."""

        def process_crc_failure() -> None:
            msg_type = self.receive_data[1]
            if msg_type not in (Receive.UNKNOWN_F1, Receive.IMAGE_DATA):  # ignore CRC errors on F1/F4 message
                self._crc_error_count += 1
                if self._crc_error_count >= MAX_CRC_ERROR:
                    self._crc_error_count = 0
                    interval = get_utc_time() - self._first_crc_error_time
                    if interval <= timedelta(seconds=CRC_ERROR_PERIOD):
                        self._report_problem(AlTerminationType.CRC_ERROR)
                    self._first_crc_error_time = get_utc_time()

        # Send an achnowledge back to the panel
        def send_ack(packet: bytearray | None = None) -> None:
            """Send ACK if packet is valid."""
            if packet is None:
                packet = bytearray()

            iscommand = len(packet) > 2 and packet[1] >= 0x40   # command message types
            panel_state_enrolled = not self.pm_download_mode and self.panel_mode in [AlPanelMode.STANDARD_PLUS, AlPanelMode.POWERLINK_BRIDGED, AlPanelMode.POWERLINK]

            # There are 2 types of acknowledge that we can send to the panel
            #    Normal    : For a normal message
            #    Powerlink : For when we are in powerlink mode
            #if not isbase and panel_state_enrolled and ispm:
            if iscommand and panel_state_enrolled:             # When in Std+, PL Mode and message type is at or above 0x40
                message = pmSendMsg[Send.ACK_PLINK]
            else:
                message = pmSendMsg[Send.ACK]   # MSG_ACK
            assert message is not None
            e = VisonicListEntry(command=message)
            self.add_message_to_send_queue(message = e, priority = MessagePriority.ACK)

        def process_received_message(ackneeded : bool, debugp : DebugLevel, packet : bytearray, msg: str) -> None:
            """Decode the received packet and call the message handler."""

            def statelist() -> list[Any]:
                sl0 = self.partition_state[0].statelist()
                sl1 = self.partition_state[1].statelist()
                sl2 = self.partition_state[2].statelist()
                return [self.panel_mode, sl0, sl1, sl2]

            # A validated packet has been received
            msg_type = packet[1]
            self._recovery.observe(packet, self.loop.time(), self._recovery_eligible())
            # log.debug(f"[data receiver] *** Received validated message {hexify(msg_type)}   packet {to_string(packet)}")
            # Send an ACK if needed
            if ackneeded:
                # log.debug(f"[data receiver] Sending an ack as needed by last panel status message {hexify(msg_type)}")
                send_ack(packet=packet)

            # Check response
            #tmplength = len(self.pm_expected_response)
            if len(self.pm_expected_response) > 0:  # and msg_type != 2:   # 2 is a simple acknowledge from the panel so ignore those  # noqa: SIM102
                # We've sent something and are waiting for a reponse - this is it
                if msg_type in self.pm_expected_response:
                    if msg_type not in Receive:
                        log.debug(f"[process_received_message] Received {msg}   raw packet {to_string(packet)}        {[hex(no).upper() for no in self.pm_expected_response]}, received message type is not known and is in the expected response, how has this happened?")
                        self.pm_expected_response = set()
                    else:
                        r = Receive(msg_type)
                        self.pm_expected_response.remove(r)

            if debugp == DebugLevel.FULL:
                log.debug(f"[process_received_message] Received {msg}   raw packet {to_string(packet)}          response list {[hex(no).upper() for no in self.pm_expected_response]}")
            elif debugp == DebugLevel.CMD:
                log.debug(f"[process_received_message] Received {msg}   raw packet {to_string(packet[1:4])}          response list {[hex(no).upper() for no in self.pm_expected_response]}")

            if self.suspend_all_operations:
                # log.debug('[Disconnection] Suspended. Sorry but all operations have been suspended, please recreate connection')
                return

            # Check the current packet against the last packet to determine if they are the same
            if self._last_packet is not None:
                if self._last_packet == packet and packet[1] == Receive.STATUS_UPDATE:  # only consider A5 Receive.STATUS_UPDATE packets for consecutive error
                    self._last_packet_counter += 1
                else:
                    self._last_packet_counter = 0
            elif self.on_panel_communication_handler is not None:
                self.on_panel_communication_handler()

            self._last_packet = packet

            if self._last_packet_counter == SAME_PACKET_ERROR:
                log.debug(f"[process_received_message] Had the same packet for {SAME_PACKET_ERROR} times in a row : {to_string(packet)}")
                self._report_problem(AlTerminationType.SAME_PACKET_ERROR)
                return

            # Handle the message
            # Record all main variables to see if the message content changes any
            old_state = statelist() # make it a function so if it's changed it remains consistent
            old_power_master = self.power_master

            #process_ab         = not self.pm_download_mode and self.panel_mode in [AlPanelMode.STANDARD_PLUS, AlPanelMode.POWERLINK]
            process_ab          = not self.pm_download_mode and not self.force_standard_mode and self.panel_mode not in [AlPanelMode.POWERLINK_BRIDGED]
            process_normal_data = not self.pm_download_mode and self.panel_mode in [AlPanelMode.STANDARD, AlPanelMode.MINIMAL_ONLY, AlPanelMode.STANDARD_PLUS, AlPanelMode.POWERLINK_BRIDGED, AlPanelMode.POWERLINK]
            process_b0          = self.enable_b0_receive_processing or process_normal_data

            pushchange = self._process_received_packet(packet, process_ab, process_normal_data, process_b0, self.pm_download_mode)

            if self.send_panel_event_data(): # sent at least 1 event so no need to send PUSH_CHANGE
                pushchange = False

            if pushchange or old_power_master != self.power_master or old_state != statelist():   # make statelist a function so if it's changed it remains consistent
                self.send_panel_update(AlCondition.PUSH_CHANGE)  # push through a panel update to the HA Frontend

        if self.suspend_all_operations:
            return

        pdu_len = len(self.receive_data)                                      # Length of the received data so far
        # If we're receiving a variable length message and we're at the position in the message where we get the variable part
        if not isinstance(self.pm_current_pdu, dict):  # noqa: SIM102
            # log.debug(f"[data receiver] {self.pm_current_pdu.isvariablelength} {pdu_len == self.pm_current_pdu.varlenbytepos}")
            if self.pm_current_pdu.isvariablelength and pdu_len == self.pm_current_pdu.varlenbytepos:
                # Determine total length of the message by getting the variable part int(data) and adding it to the fixed length part
                self.pm_incoming_pdu_len = self.pm_current_pdu.length + int(data)
                self.pm_flexible_length = self.pm_current_pdu.flexiblelength
                #log.debug(f"[data receiver] Variable length Message Being Received  Message Type {hex(self.receive_data[1]).upper()}     pm_incoming_pdu_len {self.pm_incoming_pdu_len}   data var {int(data)}")

        # If we were expecting a message of a particular length (i.e. self.pm_incoming_pdu_len > 0) and what we have is already greater then that length then dump the message and resynchronise.
        if 0 < self.pm_incoming_pdu_len <= pdu_len:                             # waiting for pm_incoming_pdu_len bytes but got more and haven't been able to validate a PDU
            log.info(f"[data receiver] PDU Too Large: Dumping current buffer {to_string(self.receive_data)}    The next byte is {hex(data).upper()}")
            pdu_len = 0                                                      # Reset the incoming data to 0 length
            self._reset_message_data()

        # If this is the start of a new message,
        #      then check to ensure it is a PACKET_HEADER (message preamble)
        if pdu_len == 0:
            self._reset_message_data()
            if data == Packet.HEADER:  # preamble
                self.receive_data.append(data)
                #log.debug(f"[data receiver] Starting PDU {to_string(self.receive_data)}")
            # else we're trying to resync and walking through the bytes waiting for a Packet.HEADER preamble byte

        elif pdu_len == 1:
            #log.debug(f"[data receiver] Received message Type {data}")
            if data != Receive.DUMMY_MESSAGE and data in pmReceiveMsg:       # Is it a message type that we know about
                self.pm_current_pdu = pmReceiveMsg[Receive(data)]              # set to current message type parameter settings for length, does it need an ack etc
                self.receive_data.append(data)                                # Add on the message type to the buffer
                if not isinstance(self.pm_current_pdu, dict):
                    self.pm_incoming_pdu_len = self.pm_current_pdu.length         # for variable length messages this is the fixed length and will work with this algorithm until updated.
                #log.debug(f"[data receiver] Building PDU: It's a message {hex(data).upper()}; pm_incoming_pdu_len = {self.pm_incoming_pdu_len}   variable = {self.pm_current_pdu.isvariablelength}")
            elif data in (Receive.DUMMY_MESSAGE, 0xFD):                      # Special case for pocket and PowerMaster 10
                log.info(f"[data receiver] Received message type {hexify(data)} so not processing it")
                self._reset_message_data()
            else:
                # build an unknown PDU. As the length is not known, leave self.pm_incoming_pdu_len set to 0 so we just look for Packet.FOOTER as the end of the PDU
                self.pm_current_pdu = pmReceiveMsg[Receive(0)]                 # Set to unknown message structure to get settings, varlenbytepos is -1
                self.pm_incoming_pdu_len = 0                                    # self.pm_incoming_pdu_len should already be set to 0 but just to make sure !!!
                log.warning(f"[data receiver] Warning : Construction of incoming packet unknown - Message Type {hex(data).upper()}")
                self.receive_data.append(data)                                # Add on the message type to the buffer

        elif pdu_len == 2 and isinstance(self.pm_current_pdu, dict):
            #log.debug(f"[data receiver] Building PDU: It's a variable message {hex(self.receive_data[0]).upper()} {hex(data).upper()}")
            if data in self.pm_current_pdu:
                self.pm_current_pdu = self.pm_current_pdu[data]
                #log.debug("[data receiver] Building PDU:   doing it properly")
            else:
                self.pm_current_pdu = self.pm_current_pdu[0]                     # All should have a 0 entry so use as default when unknown
                #log.debug(f"[data receiver] Building PDU: It's a variable message {hex(self.receive_data[0]).upper()} {hex(data).upper()} BUT it is unknown")
            self.pm_incoming_pdu_len = self.pm_current_pdu.length                 # for variable length messages this is the fixed length and will work with this algorithm until updated.
            self.receive_data.append(data)                                    # Add on the message type to the buffer

        elif self.pm_flexible_length > 0 and data == Packet.FOOTER and pdu_len + 1 < self.pm_incoming_pdu_len and (self.pm_incoming_pdu_len - pdu_len) < self.pm_flexible_length:
            # Only do this when:
            #       Looking for "flexible" messages
            #              At the time of writing this, only the 0x3F EPROM Download PDU does this with some PowerMaster panels
            #       Have got the Packet.FOOTER message terminator
            #       We have not yet received all bytes we expect to get
            #       We are within 5 bytes of the expected message length, self.pm_incoming_pdu_len - pdu_len is the old length as we already have another byte in data
            #              At the time of writing this, the 0x3F was always only up to 3 bytes short of the expected length and it would pass the CRC checks
            # Do not do this when (pdu_len + 1 == self.pm_incoming_pdu_len) i.e. the correct length
            # There is possibly a fault with some panels as they sometimes do not send the full EPROM data.
            #    - Rather than making it panel specific I decided to make this a generic capability
            self.receive_data.append(data)  # add byte to the message buffer
            if isinstance(self.pm_current_pdu, PanelCallBack) and self._validate_pdu(self.pm_current_pdu.checksum, self.receive_data):  # if the message passes CRC checks then process it
                # We've got a validated message
                #log.debug(f"[data receiver] Validated PDU: Got Validated PDU type {hexify(int(self.receive_data[1]))}   data {to_string(self.receive_data)}")
                process_received_message(ackneeded=self.pm_current_pdu.ackneeded, debugp=self.pm_current_pdu.debugprint, msg=self.pm_current_pdu.msg, packet=self.receive_data)
                self._reset_message_data()

        elif (self.pm_incoming_pdu_len == 0 and data == Packet.FOOTER) or (pdu_len + 1 == self.pm_incoming_pdu_len): # postamble (the +1 is to include the current data byte)
            # (waiting for Packet.FOOTER and got it) OR (actual length == calculated expected length)
            self.receive_data.append(data)  # add byte to the message buffer
            #log.debug(f"[data receiver] Building PDU: Checking it {to_string(self.receive_data)}")
            msg_type = self.receive_data[1]
            if isinstance(self.pm_current_pdu, PanelCallBack) and self._validate_pdu(self.pm_current_pdu.checksum, self.receive_data):
                # We've got a validated message
                #log.debug(f"[data receiver] Building PDU: Got Validated PDU type {hexify(int(msg_type))}   data {to_string(self.receive_data)}")
                if self.pm_current_pdu.varlenbytepos < 0:  # is it an unknown message i.e. varlenbytepos is -1
                    log.warning(f"[data receiver] Received Valid but Unknown PDU {hex(msg_type)}")
                    send_ack()  # assume we need to send an ack for an unknown message
                else:  # Process the received known message
                    process_received_message(ackneeded=self.pm_current_pdu.ackneeded, debugp=self.pm_current_pdu.debugprint, msg=self.pm_current_pdu.msg, packet=self.receive_data)
                self._reset_message_data()
            else:
                # CRC check failed, create a message for the log file and process it as a failure
                if isinstance(self.pm_current_pdu, PanelCallBack):
                    match (self.pm_current_pdu.checksum):
                        case ChecksumType.IGNORE:
                            mess = "Checksum ignored, header and footer must be wrong"
                        case ChecksumType.IMAGE_DATA:
                            a,b = self.f4_checksum(self.receive_data[1:-3])
                            mess = f"{hexify(a)}/{hexify(b)}"
                            pattern = bytearray([0x0d, 0xF4, 0x05])
                            index = self.receive_data[1:].find(pattern)
                            if index != -1:
                                mess = f"{mess}, with a contained F4 05 at offset {index}"
                        case _:
                            a = self._calculate_crc(self.receive_data[1:-2])[0]  # this is just used to output to the log file
                            mess = f"{hexify(a)}"
                else:
                    mess = "Unknown message type"

                if len(self.receive_data) > PACKET_MAX_SIZE:
                    # If the length exceeds the max PDU size from the panel then stop and resync
                    log.warning(f"[data receiver] PDU with CRC error Message = {to_string(self.receive_data)}   checksum calcs: {mess}")
                    process_crc_failure()
                    self._reset_message_data()
                elif self.pm_incoming_pdu_len == 0:
                    if msg_type in pmReceiveMsg:
                        # A known message with zero length and an incorrect checksum. Reset the message data and resync
                        log.warning(f"[data receiver] Warning : Construction of zero length incoming packet validation failed - Message = {to_string(self.receive_data)}  checksum calcs: {mess}")

                        # Send an ack even though the its an invalid packet to prevent the panel getting confused
                        if isinstance(self.pm_current_pdu, PanelCallBack) and self.pm_current_pdu.ackneeded:
                            # log.debug(f"[data receiver] Sending an ack as needed by last panel status message {hexify(msg_type)}")
                            send_ack(packet=self.receive_data)

                        # Dump the message and carry on
                        process_crc_failure()
                        self._reset_message_data()
                    else:  # if msg_type != Receive.UNKNOWN_F1:        # ignore CRC errors on F1 message
                        # When self.pm_incoming_pdu_len == 0 then the message is unknown, the length is not known and we're waiting for a Packet.FOOTER where the checksum is correct, so carry on
                        log.debug(f"[data receiver] Building PDU: Length is {len(self.receive_data)} bytes (apparently PDU not complete)  {to_string(self.receive_data)}  checksum calcs: {mess}")
                else:
                    # When here then the message is a known message type of the correct length but has failed it's validation
                    log.warning(f"[data receiver] Warning : Construction of incoming packet validation failed - Message = {to_string(self.receive_data)}   checksum calcs: {mess}")

                    # Send an ack even though the its an invalid packet to prevent the panel getting confused
                    if isinstance(self.pm_current_pdu, PanelCallBack) and self.pm_current_pdu.ackneeded:
                        # log.debug(f"[data receiver] Sending an ack as needed by last panel status message {hexify(msg_type)}")
                        send_ack(packet=self.receive_data)

                    # Dump the message and carry on
                    process_crc_failure()
                    self._reset_message_data()

        elif pdu_len <= PACKET_MAX_SIZE:
            # log.debug(f"[data receiver] Current PDU {to_string(self.receive_data)}   adding {hexify(data)}")
            self.receive_data.append(data)
        else:
            log.debug(f"[data receiver] Dumping Current PDU {to_string(self.receive_data)}")
            self._reset_message_data()
        # log.debug(f"[data receiver] Building PDU {to_string(self.receive_data)}")

    def add_message_to_send_queue(
        self,
        message : Send | bytearray | VisonicListEntry | None,
        priority : MessagePriority = MessagePriority.NORMAL,
        options : list[tuple[int,int|bytearray]] | None = None,
        response : list[Receive] | None = None
    ) -> None:
        """Add a message to the send queue, the despatcher manages the actual sending and the timing."""
        if message is not None:
            if isinstance(message, Send):
                m = pmSendMsg.get(message)
                assert m is not None
                e = VisonicListEntry(command = m, response = response, options = [] if options is None else options)
            elif isinstance(message, bytearray):
                e = VisonicListEntry(raw = message, response = response, options = [] if options is None else options)
            else:
                e = message
            #else:
            #    log.error(f"[add_message_to_send_queue] Message not added as not a string and not a bytearray, it is of type {type(message)}")
            #    return

            if (f := self._send_queue.find(e)) is not None:  # noqa: SIM102
                if f[0] != MessagePriority.ACK:     # Multiple acknowledge messages are allowed
                    if priority == f[0]:
                        log.debug(f"[add_message_to_send_queue] Adding panel message at priority {priority.name} that is already in the queue {f[1]}")
                    else:
                        log.info(f"[add_message_to_send_queue] Adding panel message at priority {priority.name} that is already in the queue {f[0]} {f[1]}   (the priority is different)")

            self._send_queue_put_nowait((int(priority), e))
