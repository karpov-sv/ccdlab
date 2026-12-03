#!/usr/bin/env python3

"""
Template for a daemon that runs a PID control loop driving the QPX600D
power supply's output current (qpx600d.py) from the FAST camera's
temperature, using simple-pid (https://pypi.org/project/simple-pid/,
`pip install simple-pid`).

Two different ways of reaching the other daemons are used here, on purpose:

  - qpx600d is connected to DIRECTLY (its own daemon port, see monitor.ini,
    default 7036), because this daemon needs to CONTROL it - configure the
    channel once on connect (fixed voltage/OVP/OCP, output on - see
    QPX600DPeerProtocol.configure()), then keep adjusting its current limit
    every `period` seconds. Going through the monitor hub ('send qpx600d
    ...') would work too, but adds an extra hop and a dependency on the hub
    being up just to flip an output; a daemon whose job is to actively
    drive qpx600d should hold its own connection to it.

  - the FAST camera daemon has no such direct protocol to connect to (see
    https://github.com/karpov-sv/fast/blob/master/webfast.py - it only
    exposes a raw hardware socket and an HTTP/JSON gateway, neither of
    which speaks the ccdlab daemon protocol), so its status is instead read
    from the central monitor daemon (monitor.py, port 7100 by default),
    which already polls every registered daemon - including fast - and
    aggregates their status. Sending it 'get_status' returns a flat
    'status nconnected=N qpx600d=1 ... fast=1 fast.camera_temperature=-10.2
    ...' reply (parseable with command.Command - see
    MonitorFactory.getStatus() in monitor.py), from which
    'fast.camera_temperature' is what the PID loop reads as its process
    variable.

Both status dicts and the PID state are kept in the shared `obj` dict.
Every PID parameter is meant to be configured at run time through this
daemon's own protocol, not hardcoded - command-line options only supply
their initial values:

  - 'set_setpoint <value>'       - target fast.camera_temperature, degrees C
  - 'set_tunings <kp> <ki> <kd>' - PID gains
  - 'set_period <seconds>'       - loop period
  - 'set_ff_tau <seconds>'       - feedforward lowpass filter time constant

Copy this file and adapt processMessage()/PIDController.run() to build a
concrete daemon - e.g. a different process variable, a different qpx600d
channel, or extra safety interlocks (OCP/OVP are already fixed once at
configure() time so the PID loop itself can never command an unsafe
voltage).
"""

import math
import re

from daemon import SimpleFactory, SimpleProtocol, catch
from command import Command
from twisted.internet.task import LoopingCall
from simple_pid import PID

RE_SET_PERIOD = re.compile(r"\:?SET_PERIOD\s+(?P<val>\d+\.?\d*)\b")
RE_SET_SETPOINT = re.compile(r"\:?SET_SETPOINT\s+(?P<val>-?\d+\.?\d*)\b")
RE_SET_TUNINGS = re.compile(
    r"\:?SET_TUNINGS\s+(?P<kp>-?\d+\.?\d*)\s+(?P<ki>-?\d+\.?\d*)\s+(?P<kd>-?\d+\.?\d*)\b"
)
RE_SET_FF_TAU = re.compile(r"\:?SET_FF_TAU\s+(?P<val>\d+\.?\d*)\b")


class DaemonProtocol(SimpleProtocol):
    """Handles connections from other ccdlab clients to this daemon's own port"""

    _debug = False  # Display all traffic for debug purposes

    @catch
    def processMessage(self, string):
        cmd = SimpleProtocol.processMessage(self, string)
        if cmd is None:
            return
        obj = self.object
        string = string.strip()
        STRING = string.upper()

        if string == "get_status":
            pid = obj["pid"]
            kp, ki, kd = pid.pid.tunings
            self.message(
                "status qpx600d_connected=%s monitor_connected=%s "
                "pid_channel=%s pid_period=%g pid_setpoint=%g "
                "pid_kp=%g pid_ki=%g pid_kd=%g pid_ff_tau=%g "
                "pid_temperature=%s pid_feedback_current=%s "
                "pid_feedforward_current=%s pid_output_current=%s %s %s"
                % (
                    obj["qpx600d_connected"],
                    obj["monitor_connected"],
                    pid.channel,
                    pid.period,
                    pid.setpoint,
                    kp,
                    ki,
                    kd,
                    pid.ff_filter.tau,
                    obj["pid_temperature"],
                    obj["pid_feedback_current"],
                    obj["pid_feedforward_current"],
                    obj["pid_output_current"],
                    " ".join(
                        "qpx600d.%s=%s" % (k, v)
                        for k, v in obj["qpx600d_status"].items()
                    ),
                    " ".join(
                        "%s=%s" % (k, v) for k, v in obj["monitor_status"].items()
                    ),
                )
            )
            return

        match = RE_SET_PERIOD.match(STRING)
        if match:
            obj["pid"].set_period(float(match.group("val")))
            self.message("period=%g" % obj["pid"].period)
            return

        match = RE_SET_SETPOINT.match(STRING)
        if match:
            obj["pid"].set_setpoint(float(match.group("val")))
            self.message("setpoint=%g" % obj["pid"].setpoint)
            return

        match = RE_SET_TUNINGS.match(STRING)
        if match:
            obj["pid"].set_tunings(
                float(match.group("kp")),
                float(match.group("ki")),
                float(match.group("kd")),
            )
            self.message("tunings=%g,%g,%g" % obj["pid"].pid.tunings)
            return

        match = RE_SET_FF_TAU.match(STRING)
        if match:
            obj["pid"].set_ff_tau(float(match.group("val")))
            self.message("ff_tau=%g" % obj["pid"].ff_filter.tau)
            return

        # Anything else is forwarded straight to qpx600d, so this daemon's
        # own port can also be used to control it directly (e.g. engage1,
        # SETV1 12.0, V1? - see qpx600d.py for the full command set). Note
        # that the PID loop will keep overwriting the current limit on its
        # own schedule, so manual 'I1 ...' commands sent here are only
        # useful for testing. Any reply (e.g. to a query) comes back
        # asynchronously and is broadcast to all of this daemon's own
        # clients by QPX600DPeerProtocol.processMessage() below - there is
        # no per-caller routing in this template.
        if obj["qpx600d_connected"]:
            obj["qpx600d"].messageAll(string, type="qpx600d")


class QPX600DPeerProtocol(SimpleProtocol):
    """
    Outgoing connection to the qpx600d daemon, held directly (rather than
    going through the monitor hub) so this daemon can both read its status
    and issue control commands to it at will. Polls its status at _refresh
    interval and keeps the latest reply in obj['qpx600d_status'].
    """

    _debug = False  # Display all traffic for debug purposes
    _refresh = 1.0

    # Set as class attributes from the command-line options before the
    # factory is built (see __main__), since buildProtocol() instantiates
    # this class with no arguments. These are the "configure the power
    # source" part of the template - fixed once per connection, never
    # touched by the PID loop (which only ever adjusts the current limit).
    channel = "1"
    setup_voltage = 24.0
    setup_ovp = 30.0
    setup_ocp = 5.0

    @catch
    def connectionMade(self):
        SimpleProtocol.connectionMade(self)
        self.name = "qpx600d"
        self.type = "qpx600d"
        self.object["qpx600d_connected"] = 1
        self.configure()

    @catch
    def connectionLost(self, reason):
        self.object["qpx600d_connected"] = 0
        self.object["qpx600d_status"] = {}
        SimpleProtocol.connectionLost(self, reason)

    @catch
    def configure(self):
        """
        Put the controlled channel into a known, safe state whenever the
        connection is (re-)established: fixed voltage, OVP and OCP, output
        current starting at 0, output switched on.
        """
        self.message(
            "SETUP%s %g 0 %g %g"
            % (self.channel, self.setup_voltage, self.setup_ovp, self.setup_ocp)
        )
        self.message("ENGAGE%s" % self.channel)

    @catch
    def processMessage(self, string):
        cmd = Command(string)
        if cmd.name == "status":
            self.object["qpx600d_status"] = cmd.kwargs
        else:
            # Reply to a command forwarded from DaemonProtocol (e.g. 'V1?')
            self.object["daemon"].messageAll(string)

    @catch
    def update(self):
        self.message("get_status")


class MonitorPeerProtocol(SimpleProtocol):
    """
    Outgoing connection to the central monitor daemon (see monitor.py /
    monitor.ini), used here only to read the FAST camera's status - which
    has no direct protocol of its own to connect to (see module docstring).
    Polls the hub's aggregated status at _refresh interval and keeps the
    latest reply - a flat dict of dotted keys such as
    'fast.camera_temperature' and 'fast.fps' (it will also contain
    'qpx600d.*' duplicating obj['qpx600d_status'], since the hub polls
    qpx600d too; that's harmless, just redundant) - in obj['monitor_status'].
    """

    _debug = False  # Display all traffic for debug purposes
    _refresh = 1.0

    @catch
    def connectionMade(self):
        SimpleProtocol.connectionMade(self)
        self.object["monitor_connected"] = 1

    @catch
    def connectionLost(self, reason):
        self.object["monitor_connected"] = 0
        self.object["monitor_status"] = {}
        SimpleProtocol.connectionLost(self, reason)

    @catch
    def processMessage(self, string):
        cmd = Command(string)
        if cmd.name == "status":
            self.object["monitor_status"] = cmd.kwargs

    @catch
    def update(self):
        self.message("get_status")


class LowPassFilter:
    """
    First-order (exponential) lowpass filter, parameterized by a time
    constant rather than a fixed per-step alpha, so it stays correct even
    if the caller's sampling period changes at runtime (e.g. via
    'set_period').
    """

    def __init__(self, tau, initial=None):
        self.tau = tau
        self.value = initial

    def update(self, raw, dt):
        if self.value is None:
            # Jump straight to the first real value instead of ramping up
            # from an arbitrary starting point.
            self.value = raw
        elif self.tau <= 0 or dt <= 0:
            self.value = raw
        else:
            alpha = 1.0 - math.exp(-dt / self.tau)
            self.value += alpha * (raw - self.value)
        return self.value


class PIDController:
    """
    The part of the template that actually does something: every `period`
    seconds, reads the FAST camera temperature
    (obj['monitor_status']['fast.camera_temperature']) and feeds it to a
    simple_pid.PID loop whose output is sent to qpx600d as the new current
    limit on `channel` (the device's native 'I<n> <value>' command, via a
    plain passthrough through qpx600d.py).

    All three gains, the setpoint and the period are "PID parameters" in
    the sense of the module docstring: they have command-line defaults
    (see __main__) but are meant to be changed at run time via
    DaemonProtocol's 'set_setpoint'/'set_tunings'/'set_period'/'set_ff_tau'
    commands,
    not hardcoded.

    Note on sign: simple_pid computes error = setpoint - measurement and
    output = Kp*error + ... . This loop is REVERSE-ACTING - more current
    means a COLDER camera, i.e. the process gain is negative - so the
    gains here must be negative too (e.g. kp=-1.0), not positive. With
    positive gains the loop would run backwards: it would drive the
    current to its *minimum* while the camera is too warm (error very
    negative) instead of to its maximum.

    Feedforward: get_idle_current(setpoint) and get_fps_current(fps)
    predict the steady-state current a given (setpoint, fps) combination
    needs, from a calibration done ahead of time. Adding their sum to the
    PID's feedback term means the feedback only has to correct for the
    *error* in that prediction, instead of having to integrate its way up
    to the right current from scratch every time the setpoint or fps
    changes - much faster settling, less overshoot. Since fps can change
    abruptly (e.g. the camera is reconfigured) and we don't want that to
    show up as a current step, the raw feedforward is smoothed through
    `ff_filter` (a LowPassFilter with time constant `ff_tau`) before use.

    Rather than computing feedback + feedforward and clamping the sum
    afterwards, the feedforward is folded into the PID's own
    output_limits each cycle: pid.output_limits = (I_MIN - ff, I_MAX - ff).
    That way simple_pid's internal saturation/anti-windup logic is always
    working against the limits that are actually correct for the
    feedback-only term, so feedback + ff lands in [I_MIN, I_MAX] exactly,
    with no separate clamping step and no windup mismatch.
    """

    def __init__(
        self,
        obj,
        channel="1",
        setpoint=0.0,
        kp=-1.0,
        ki=-0.1,
        kd=0.0,
        output_limits=(0.0, 5.0),
        period=5.0,
        ff_tau=30.0,
    ):
        self.object = obj
        self.channel = channel
        self.period = period
        self.current_min, self.current_max = output_limits

        self.pid = PID(kp, ki, kd, setpoint=setpoint, output_limits=output_limits)
        # We drive the PID ourselves at our own `period`, rather than
        # letting it gate itself against a separate internal sample_time.
        self.pid.sample_time = None

        self.ff_filter = LowPassFilter(ff_tau)

        self._looping_call = LoopingCall(self.run)

    @property
    def setpoint(self):
        return self.pid.setpoint

    def set_setpoint(self, value):
        self.pid.setpoint = value

    def set_tunings(self, kp, ki, kd):
        self.pid.tunings = (kp, ki, kd)

    def set_ff_tau(self, tau):
        self.ff_filter.tau = tau

    def start(self):
        self._looping_call.start(self.period, now=False)

    def set_period(self, period):
        self.period = period
        if self._looping_call.running:
            self._looping_call.stop()
        self._looping_call.start(self.period, now=False)

    @staticmethod
    def get_idle_current(setpoint):
        """Steady-state current (A) needed at `setpoint` with the camera idle (0 fps), from calibration"""
        return (
            4.4674936589324865
            + -0.19268292072093915 * setpoint
            + 0.002002264931486991 * setpoint**2
        )

    @staticmethod
    def get_fps_current(fps):
        """Extra steady-state current (A) needed on top of the idle current for a given frame rate, from calibration"""
        return 0.1365829952860742 * fps

    @catch
    def run(self):
        obj = self.object
        if not obj["qpx600d_connected"]:
            return

        temperature = obj["monitor_status"].get("fast.camera_temperature")
        if temperature is None:
            print("PIDController: no fast.camera_temperature yet, skipping")
            return

        try:
            temperature = float(temperature)
        except ValueError:
            print(
                "PIDController: cannot parse fast.camera_temperature=%r" % temperature
            )
            return

        fps_raw = obj["monitor_status"].get("fast.fps")
        try:
            fps = float(fps_raw) if fps_raw is not None else 0.0
        except ValueError:
            print("PIDController: cannot parse fast.fps=%r, using 0" % fps_raw)
            fps = 0.0

        ff_raw = self.get_idle_current(self.setpoint) + self.get_fps_current(fps)
        feedforward = self.ff_filter.update(ff_raw, self.period)

        # Shift the feedback's own output_limits by the feedforward so its
        # internal clamping/anti-windup reasons about the right bounds.
        self.pid.output_limits = (
            self.current_min - feedforward,
            self.current_max - feedforward,
        )
        feedback = self.pid(temperature)
        current = feedback + feedforward

        obj["pid_temperature"] = temperature
        obj["pid_feedback_current"] = feedback
        obj["pid_feedforward_current"] = feedforward
        obj["pid_output_current"] = current

        obj["qpx600d"].messageAll("I%s %g" % (self.channel, current), type="qpx600d")


if __name__ == "__main__":
    from optparse import OptionParser

    parser = OptionParser(usage="usage: %prog [options] arg")
    parser.add_option(
        "-p",
        "--port",
        help="Daemon port",
        action="store",
        dest="port",
        type="int",
        default=7037,
    )
    parser.add_option(
        "-n",
        "--name",
        help="Daemon name",
        action="store",
        dest="name",
        default="template",
    )
    parser.add_option(
        "--qpx-host",
        help="qpx600d daemon host",
        action="store",
        dest="qpx_host",
        default="localhost",
    )
    parser.add_option(
        "--qpx-port",
        help="qpx600d daemon port",
        action="store",
        dest="qpx_port",
        type="int",
        default=7036,
    )
    parser.add_option(
        "--qpx-poll-period",
        help="qpx600d status poll period, seconds",
        action="store",
        dest="qpx_poll_period",
        type="float",
        default=1.0,
    )
    parser.add_option(
        "--channel",
        help="qpx600d output channel to configure and control (1 or 2)",
        action="store",
        dest="channel",
        default="1",
    )
    parser.add_option(
        "--voltage",
        help="Fixed output voltage set once on the controlled channel, Volts",
        action="store",
        dest="voltage",
        type="float",
        default=10.0,
    )
    parser.add_option(
        "--ovp",
        help="Over-voltage protection set once on the controlled channel, Volts",
        action="store",
        dest="ovp",
        type="float",
        default=15.0,
    )
    parser.add_option(
        "--ocp",
        help="Over-current protection set once on the controlled channel, Amps",
        action="store",
        dest="ocp",
        type="float",
        default=7.5,
    )
    parser.add_option(
        "--current-min",
        help="Minimum output current the PID loop may command, Amps",
        action="store",
        dest="current_min",
        type="float",
        default=0.0,
    )
    parser.add_option(
        "--current-max",
        help="Maximum output current the PID loop may command, Amps",
        action="store",
        dest="current_max",
        type="float",
        default=5.0,
    )
    parser.add_option(
        "--setpoint",
        help="Initial target fast.camera_temperature, degrees C "
        "(change at run time with 'set_setpoint <value>')",
        action="store",
        dest="setpoint",
        type="float",
        default=10.0,
    )
    parser.add_option(
        "--kp",
        help="Initial PID proportional gain - negative, since this is a "
        "reverse-acting loop (more current = colder camera); "
        "change at run time with 'set_tunings'",
        action="store",
        dest="kp",
        type="float",
        default=-0.1,
    )
    parser.add_option(
        "--ki",
        help="Initial PID integral gain - negative, see --kp; "
        "change at run time with 'set_tunings'",
        action="store",
        dest="ki",
        type="float",
        default=-0.0007407407407407408,
    )
    parser.add_option(
        "--kd",
        help="Initial PID derivative gain (change at run time with 'set_tunings')",
        action="store",
        dest="kd",
        type="float",
        default=0.0,
    )
    parser.add_option(
        "--ff-tau",
        help="Initial feedforward lowpass filter time constant, seconds "
        "(change at run time with 'set_ff_tau <seconds>')",
        action="store",
        dest="ff_tau",
        type="float",
        default=10.0,
    )
    parser.add_option(
        "--monitor-host",
        help="Monitor daemon host",
        action="store",
        dest="monitor_host",
        default="localhost",
    )
    parser.add_option(
        "--monitor-port",
        help="Monitor daemon port",
        action="store",
        dest="monitor_port",
        type="int",
        default=7100,
    )
    parser.add_option(
        "--monitor-poll-period",
        help="Monitor status poll period, seconds",
        action="store",
        dest="monitor_poll_period",
        type="float",
        default=1.0,
    )
    parser.add_option(
        "--period",
        help="Initial PID loop period, seconds (change at run time with 'set_period')",
        action="store",
        dest="period",
        type="float",
        default=1.0,
    )
    parser.add_option(
        "-D", "--debug", help="Debug mode", action="store_true", dest="debug"
    )
    options, args = parser.parse_args()

    # Object holding actual state and work logic.
    # May be anything that will be passed by reference - list, dict, object etc
    obj = {
        "qpx600d_connected": 0,
        "qpx600d_status": {},
        "monitor_connected": 0,
        "monitor_status": {},
        "pid_temperature": None,
        "pid_feedback_current": None,
        "pid_feedforward_current": None,
        "pid_output_current": None,
    }

    QPX600DPeerProtocol._refresh = options.qpx_poll_period
    QPX600DPeerProtocol.channel = options.channel
    QPX600DPeerProtocol.setup_voltage = options.voltage
    QPX600DPeerProtocol.setup_ovp = options.ovp
    QPX600DPeerProtocol.setup_ocp = options.ocp
    MonitorPeerProtocol._refresh = options.monitor_poll_period

    # Factories for daemon and the two peer connections
    daemon = SimpleFactory(DaemonProtocol, obj)
    qpx600d = SimpleFactory(QPX600DPeerProtocol, obj)
    monitor = SimpleFactory(MonitorPeerProtocol, obj)
    if options.debug:
        daemon._protocol._debug = True
        qpx600d._protocol._debug = True
        monitor._protocol._debug = True
    daemon.name = options.name
    obj["daemon"] = daemon
    obj["qpx600d"] = qpx600d
    obj["monitor"] = monitor

    pid = PIDController(
        obj,
        channel=options.channel,
        setpoint=options.setpoint,
        kp=options.kp,
        ki=options.ki,
        kd=options.kd,
        output_limits=(options.current_min, options.current_max),
        period=options.period,
        ff_tau=options.ff_tau,
    )
    obj["pid"] = pid

    # Incoming connections
    daemon.listen(options.port)
    # Outgoing connection directly to qpx600d, for control
    qpx600d.connect(options.qpx_host, options.qpx_port)
    # Outgoing connection to the monitor hub, for the FAST camera's status
    monitor.connect(options.monitor_host, options.monitor_port)
    # The PID loop
    pid.start()

    daemon._reactor.run()
