#!/usr/bin/env python3

import datetime
import numpy as np
import re

from daemon import SimpleFactory, SimpleProtocol, catch


# --- Client-facing command regexes, compiled once at import time ---------

RE_ENGAGE_WORD = re.compile(r'\:?ENGAGE(?P<val>[1-2])\b')
RE_ENGAGE_OP = re.compile(r'\:?OP(?P<val>[1-2])\.1')
RE_DISENGAGE_WORD = re.compile(r'\:?DISENGAGE(?P<val>[1-2])\b')
RE_DISENGAGE_OP = re.compile(r'\:?OP(?P<val>[1-2])\.0')
RE_SETUP = re.compile(r'\:?SETUP(?P<ch>[1-2])\s+(?P<v>\d+\.?\d*)\s+(?P<i>\d+\.?\d*)\s+'
                      r'(?P<ovp>\d+\.?\d*)\s+(?P<ocp>\d+\.?\d*)\b')
RE_SETV = re.compile(r'\:?SETV(?P<ch>[1-2])\s+(?P<v>\d+\.?\d*)\b')


def _set_param(obj, hw, source, ch, hw_prefix, obj_key, value):
    """Send a 'CMD<ch> value' command to the hardware and update the cached status"""
    hw.messageAll(hw_prefix + ch + ' ' + value + '\n', type='hw', keep=False, source=source)
    obj[obj_key + ch] = float(value)


def _handle_engage(obj, hw, source, match):
    ch = match.group('val')
    hw.messageAll('OP' + ch + ' 1\n', type='hw', keep=False, source=source)
    obj['VOut' + ch] = 1


def _handle_disengage(obj, hw, source, match):
    ch = match.group('val')
    hw.messageAll('OP' + ch + ' 0\n', type='hw', keep=False, source=source)
    obj['VOut' + ch] = 0


def _handle_setup(obj, hw, source, match):
    """Configure a channel in one go: voltage, current limit, OVP and OCP"""
    ch = match.group('ch')
    _set_param(obj, hw, source, ch, 'V', 'V', match.group('v'))
    _set_param(obj, hw, source, ch, 'I', 'I', match.group('i'))
    _set_param(obj, hw, source, ch, 'OVP', 'OVP', match.group('ovp'))
    _set_param(obj, hw, source, ch, 'OCP', 'OCP', match.group('ocp'))


def _handle_setv(obj, hw, source, match):
    """Set the voltage of a single channel"""
    ch = match.group('ch')
    _set_param(obj, hw, source, ch, 'V', 'V', match.group('v'))


# Dispatch table: each entry tries its regexes (in order) against the
# upper-cased command; the first one that matches wins and its handler is
# called as handler(obj, hw, source, match).
COMMANDS = [
    ((RE_ENGAGE_WORD, RE_ENGAGE_OP), _handle_engage),
    ((RE_DISENGAGE_WORD, RE_DISENGAGE_OP), _handle_disengage),
    ((RE_SETUP,), _handle_setup),
    ((RE_SETV,), _handle_setv),
]


class DaemonProtocol(SimpleProtocol):
    _debug = False  # Display all traffic for debug purposes

    @catch
    def processMessage(self, string):
        cmd = SimpleProtocol.processMessage(self, string)
        if cmd is None:
            return
        obj = self.object
        hw = obj['hw']
        string = string.strip()
        STRING = string.upper()

        if string == 'get_status':
            self.message('status hw_connected=%s VSet1=%g VSet2=%g '
                         'V1=%g V2=%g '
                         'ILim1=%g ILim2=%g '
                         'I1=%g I2=%g '
                         'VOut1=%i VOut2=%i '
                         'OVP1=%g OVP2=%g '
                         'OCP1=%g OCP2=%g '
                         'VRANGE1=%i VRANGE2=%i' %
                         (obj['hw_connected'],
                          obj['V1'], obj['V2'],
                          obj['V1O'], obj['V2O'],
                          obj['I1'], obj['I2'],
                          obj['I1O'], obj['I2O'],
                          obj['VOut1'], obj['VOut2'],
                          obj['OVP1'], obj['OVP2'],
                          obj['OCP1'], obj['OCP2'],
                          obj['VRANGE1'], obj['VRANGE2'],))
            return
        if string == 'reset_q':
            hw.messageAll('reset_q', type='hw', keep=False, source=self.name)
            return

        for regexes, handler in COMMANDS:
            for regex in regexes:
                match = regex.match(STRING)
                if match:
                    handler(obj, hw, self.name, match)
                    return

        if STRING[-1] == '?':
            hw.messageAll(string, type='hw', keep=True, source=self.name)
        else:
            hw.messageAll(string, type='hw', keep=False, source=self.name)


# --- Hardware reply parsing -------------------------------------------
# The device's wire format is fixed-layout text (see the Remote Commands
# chapter of the instruction manual); these helpers name the slicing so the
# dispatch table below doesn't need to explain it inline.

def _parse_setpoint(string):
    """'V1 12.000\\r' / 'I1 1.00\\r' -> 12.0 / 1.0"""
    return float(string[3:-1])


def _parse_readback(string):
    """'12.340V\\r' / '1.234A\\r' -> 12.34 / 1.234"""
    return float(string[0:-2])


def _parse_onoff(string):
    """'1\\r' -> 1"""
    return int(string[0])


def _parse_trip(string):
    """'VP1 90.0\\r' / 'CP1 55.0\\r' -> 90.0 / 55.0"""
    return float(string[:-1].split()[1])


def _build_reply_handlers():
    """Map each status-poll command to the (obj key, parser) used for its reply"""
    handlers = {}
    for ch in ('1', '2'):
        handlers['I' + ch + '?'] = ('I' + ch, _parse_setpoint)
        handlers['V' + ch + '?'] = ('V' + ch, _parse_setpoint)
        handlers['V' + ch + 'O?'] = ('V' + ch + 'O', _parse_readback)
        handlers['I' + ch + 'O?'] = ('I' + ch + 'O', _parse_readback)
        handlers['OP' + ch + '?'] = ('VOut' + ch, _parse_onoff)
        handlers['OVP' + ch + '?'] = ('OVP' + ch, _parse_trip)
        handlers['OCP' + ch + '?'] = ('OCP' + ch, _parse_trip)
        handlers['VRANGE' + ch + '?'] = ('VRANGE' + ch, _parse_onoff)
    return handlers


REPLY_HANDLERS = _build_reply_handlers()


class qpx600d_Protocol(SimpleProtocol):
    _debug = False  # Display all traffic for debug purposes
    _refresh = 0.01

    def __init__(self):
        SimpleProtocol.__init__(self)
        self.commands = []  # Queue of command sent to the device which will provide replies, each entry is a dict with keys "cmd","source","timeStamp"
        self.status_commands = ['I1?', 'V1?', 'I1O?', 'V1O?', 'OP1?', 'OVP1?', 'OCP1?', 'VRANGE1?',
                                'I2?', 'V2?', 'I2O?', 'V2O?', 'OP2?', 'OVP2?', 'OCP2?', 'VRANGE2?', ]
        # Built once and reused every idle cycle in update() instead of
        # being re-allocated (and re-encoded) on every poll.
        self._status_queue = [
            {'cmd': k.encode('ascii'), 'source': 'itself', 'keep': True, 'sent': False}
            for k in self.status_commands
        ]
        self.name = 'hw'
        self.type = 'hw'
        self.lastAutoRead = datetime.datetime.utcnow()

    @catch
    def connectionMade(self):
        SimpleProtocol.connectionMade(self)
        self.commands = []
        # We will set this flag when we receive any reply from the device
        self.object['hw_connected'] = 1
        SimpleProtocol.message(self, '*RST')

    @catch
    def connectionLost(self, reason):
        self.commands = []
        SimpleProtocol.connectionLost(self, reason)
        resetObjStatus(self.object)

    @catch
    def processMessage(self, string):
        obj = self.object  # Object holding the state
        if self._debug:
            print('QPX600D >> %s' % string)
        # Update the last reply timestamp
        obj['hw_last_reply_time'] = datetime.datetime.utcnow()
        obj['hw_connected'] = 1

        if not self.commands:
            # Unsolicited reply with nothing queued - nothing to match it against
            return

        cmd = self.commands[0]
        ccmd = cmd['cmd'].decode()

        handler = REPLY_HANDLERS.get(ccmd)
        if handler is not None:
            obj_key, parser = handler
            try:
                obj[obj_key] = parser(string)
            except (ValueError, IndexError) as e:
                # Malformed/unexpected reply - log and move on rather than
                # raising (which would leave this command stuck at the head
                # of the queue forever since it would never get popped).
                print('QPX600D: could not parse reply %r to %r (%s)' % (string, ccmd, e))

        if cmd['source'] != 'itself':
            # in case the origin of the query was not itself, forward the answer to the origin
            obj['daemon'].messageAll(string, cmd['source'])
        self.commands.pop(0)

    @catch
    def update(self):
        if self._debug:
            print('--------self.commands--------------')
            for cc in self.commands:
                print(cc)
            print('----------------------')
        # first check if device is hw_connected
        if self.object['hw_connected'] == 0:
            # if not connected do not send any commands
            return

        if self.commands and not self.commands[0]['sent']:
            SimpleProtocol.message(self, self.commands[0]['cmd'])
            if not self.commands[0]['keep']:
                self.commands.pop(0)
            else:
                self.commands[0]['sent'] = True
        elif not self.commands:
            for entry in self._status_queue:
                entry['sent'] = False
            self.commands.extend(self._status_queue)

    @catch
    def message(self, string, keep=False, source='itself'):
        """
        Send the message to the controller. If keep=True, expect reply
        """
        if string == b'reset_q':
            self.commands = []
            return

        if string in [b'EER?', b'QER?']:
            self.commands.insert(0, {'cmd': string, 'source': source, 'keep': keep, 'sent': False})
            return

        n = 0
        for cc in self.commands:
            if not cc['sent']:
                break
            n += 1
        if self._debug:
            print('cmd', string, 'from', source, 'will be inserted at', n)
        self.commands.insert(n, {'cmd': string, 'source': source, 'keep': keep, 'sent': False})


def resetObjStatus(obj):
    obj['hw_connected'] = 0
    obj['I1'] = np.nan
    obj['V1'] = np.nan
    obj['I1O'] = np.nan
    obj['V1O'] = np.nan
    obj['VOut1'] = 0
    obj['OVP1'] = np.nan
    obj['OCP1'] = np.nan
    obj['VRANGE1'] = 0
    obj['I2'] = np.nan
    obj['V2'] = np.nan
    obj['I2O'] = np.nan
    obj['V2O'] = np.nan
    obj['VOut2'] = 0
    obj['OVP2'] = np.nan
    obj['OCP2'] = np.nan
    obj['VRANGE2'] = 0


if __name__ == '__main__':
    from optparse import OptionParser
    parser = OptionParser(usage="usage: %prog [options] arg")
    parser.add_option('-H', '--hw-host', help='Hardware host to connect', action='store', dest='hw_host', default='192.168.1.15')
    parser.add_option('-P', '--hw-port', help='Hardware port to connect', action='store', dest='hw_port', type='int', default=9221)
    parser.add_option('-p', '--port', help='Daemon port', action='store', dest='port', type='int', default=7036)
    parser.add_option('-n', '--name', help='Daemon name', action='store', dest='name', default='qpx600d')
    parser.add_option("-D", '--debug', help='Debug mode', action="store_true", dest="debug")
    (options, args) = parser.parse_args()
    # Object holding actual state and work logic.
    # May be anything that will be passed by reference - list, dict, object etc
    obj = {}
    resetObjStatus(obj)

    # Factories for daemon and hardware connections
    # We need two different factories as the protocols are different
    daemon = SimpleFactory(DaemonProtocol, obj)
    hw = SimpleFactory(qpx600d_Protocol, obj)
    if options.debug:
        daemon._protocol._debug = True
        hw._protocol._debug = True
    daemon.name = options.name
    obj['daemon'] = daemon
    obj['hw'] = hw
    obj['hw_last_reply_time'] = datetime.datetime(1970, 1, 1)  # Arbitrarily old time moment
    # Incoming connections
    daemon.listen(options.port)
    # Outgoing connection
    hw.connect(options.hw_host, options.hw_port)
    daemon._reactor.run()
