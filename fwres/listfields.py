"""Cheap reads for the run-time text of the 2GIG GC2 / GC2E panel screens
other than installer programming (offline reverse engineering, 2026-12-30).

Tags: "E" = GC2_FROM_GC2E_OTWFIX_T180_HONORGRANT.bin (GC2E UI)
      "G" = GC2_1.19.4_GC2e_S2_BACKPORT_EXPERIMENTAL.bin (GC2 1.19.4 UI)
Everything is keyed by SCREEN CLASS NAME.  No I/O here and no imports from
fwres.

USE
    env = Env("E", image=bytes_of_image, zone_name=f, word=f, users=set)
    res = run(PLANS["AlertsScreen"](obj, env), raw)
raw(addr, n) -> bytes, or None when that memory has not been read yet.  `run`
returns PENDING in that case (the block is in raw's own want list, exactly like
ScreenController._mem_reader), so a caller re-runs it as blocks arrive.  The
result is a Result: .text = {(x, y): str or None}, keyed by the ORIGIN of the
widget's rect like LIVE_SLOTS_BY_NAME; None = "unknown, leave the widget as it
is".  An origin that is absent is one this plan says nothing about.

Every plan assumes the caller has already checked that nav -> obj and that the
word at obj+0x50 is the screen's own vtable.

PRIVACY: NewCodeKeypad / NewLockCode / UserScreen / UsersScreen slots hold real
codes; show them, never log them.  CodeScreen keeps the digits typed so far IN
CLEAR at obj+0xD8; the reads here start above that on purpose.
"""
import struct

SLOTS = {   # same member offsets in GC2E and GC2 1.19.4
    'ActionDeleteScreen': (((0x9C,), (20, 68), 'TextBox'),),
    'ActionTypeScreen': (((0xB4, 0x9C,), (12, 4), 'Prompt'), ((0xB4, 0xA0,), (12, 24), 'Prompt')),
    'AlarmReportScreen': (((0x9C,), (20, 68), 'TextBox'), ((0xA0,), (20, 10), 'TextBox')),
    'AlarmsScreen': (((0xC0, 0x9C,), (12, 4), 'Prompt'), ((0xC0, 0xA0,), (12, 24), 'Prompt')),
    'AlertsScreen': (((0xA4, 0x9C,), (12, 4), 'Prompt'), ((0xA4, 0xA0,), (12, 24), 'Prompt')),
    'AlphaKeypadScreen': (((0x9C,), (13, 31), 'EditField'), ((0xA0,), (56, 111), 'Prompt'), ((0xA4,), (102, 157), 'Prompt'), ((0xA8,), (56, 65), 'Prompt'), ((0xAC,), (102, 65), 'Prompt'), ((0xB0,), (148, 65), 'Prompt'), ((0xB4,), (194, 65), 'Prompt'), ((0xB8,), (240, 65), 'Prompt'), ((0xBC,), (286, 65), 'Prompt'), ((0xC0,), (332, 65), 'Prompt'), ((0xC4,), (378, 65), 'Prompt'), ((0xC8,), (424, 65), 'Prompt'), ((0xCC,), (102, 111), 'Prompt'), ((0xD0,), (148, 111), 'Prompt'), ((0xD4,), (194, 111), 'Prompt'), ((0xD8,), (240, 111), 'Prompt'), ((0xDC,), (286, 111), 'Prompt'), ((0xE0,), (332, 111), 'Prompt'), ((0xE4,), (378, 111), 'Prompt'), ((0xE8,), (424, 111), 'Prompt'), ((0xEC,), (148, 157), 'Prompt'), ((0xF0,), (194, 157), 'Prompt'), ((0xF4,), (240, 158), 'Prompt'), ((0xF8,), (286, 157), 'Prompt'), ((0xFC,), (332, 158), 'Prompt'), ((0x100,), (378, 157), 'Prompt'), ((0x104,), (10, 65), 'Prompt'), ((0x10C,), (10, 164), 'Prompt')),
    'ArmingScreen': (((0xAC, 0x9C,), (12, 4), 'Prompt'), ((0xAC, 0xA0,), (12, 24), 'Prompt'), ((0xB0, 0x9C,), (64, 188), 'Prompt')),
    'AssertScreen': (((0x9C,), (20, 95), 'TextBox'), ((0xA0,), (20, 50), 'TextBox')),
    'AssociationsScreen': (((0x464, 0x9C,), (12, 4), 'Prompt'), ((0x464, 0xA0,), (12, 24), 'Prompt')),
    'BridgeStatusScreen': (((0xB0, 0x9C,), (12, 4), 'Prompt'),),
    'BrightnessVolumeScreen': (((0xA8, 0x9C,), (12, 4), 'Prompt'), ((0xA8, 0xA0,), (12, 24), 'Prompt')),
    'BypassScreen': (((0xAC, 0x9C,), (12, 4), 'Prompt'), ((0xAC, 0xA0,), (12, 24), 'Prompt')),
    'BypassedScreen': (((0xA4, 0x9C,), (12, 4), 'Prompt'), ((0xA4, 0xA0,), (12, 24), 'Prompt')),
    'ChimeScreen': (((0xA4, 0x9C,), (12, 4), 'Prompt'), ((0xA4, 0xA0,), (12, 24), 'Prompt')),
    'ChimeSetupScreen': (((0xA4, 0x9C,), (12, 4), 'Prompt'), ((0xA4, 0xA0,), (12, 24), 'Prompt')),
    'CleaningScreen': (((0x9C,), (0, 206), 'Prompt'),),
    'DayUserScheduleScreen': (((0x9C,), (68, 140), 'Prompt'), ((0xA0,), (298, 140), 'Prompt'), ((0xA4,), (68, 90), 'Prompt'), ((0xA8, 0x9C,), (12, 4), 'Prompt'), ((0xA8, 0xA0,), (12, 24), 'Prompt')),
    'DaysUserScheduleScreen': (((0x9C,), (122, 164), 'Prompt'), ((0xA0,), (352, 164), 'Prompt'), ((0xA4,), (122, 67), 'Prompt'), ((0xA8,), (122, 116), 'Prompt'), ((0xB4, 0x9C,), (12, 4), 'Prompt'), ((0xB4, 0xA0,), (12, 24), 'Prompt')),
    'DeleteMsgScreen': (((0x9C,), (20, 68), 'TextBox'),),
    'DeleteUserScreen': (((0x9C,), (20, 68), 'TextBox'),),
    'DisplayLitScreen': (((0xB4, 0x9C,), (12, 4), 'Prompt'), ((0xB4, 0xA0,), (12, 24), 'Prompt')),
    'DoorLockActionScreen': (((0xA0,), (75, 52), 'TextBox'), ((0xB8,), (75, 150), 'TextBox'), ((0xCC,), (253, 150), 'TextBox'), ((0xD4, 0x9C,), (12, 4), 'Prompt'), ((0xD4, 0xA0,), (12, 24), 'Prompt')),
    'DoorLockUsersScreen': (((0xA8, 0x9C,), (12, 4), 'Prompt'), ((0xA8, 0xA0,), (12, 24), 'Prompt')),
    'EN50131OverrideScreen': (((0xAC, 0x9C,), (12, 4), 'Prompt'), ((0xAC, 0xA0,), (12, 24), 'Prompt')),
    'EmergencyScreen': (((0xA8, 0x9C,), (12, 4), 'Prompt'), ((0xA8, 0xA0,), (12, 24), 'Prompt')),
    'EnergyGaugeSettingsScreen': (((0xB8, 0x9C,), (12, 4), 'Prompt'), ((0xB8, 0xA0,), (12, 24), 'Prompt')),
    'EnergyHistoryScreen': (((0xB4,), (74, 27), 'Prompt'), ((0xB8,), (74, 9), 'Prompt')),
    'EnergyMeterSetupScreen': (((0xA8, 0x9C,), (12, 4), 'Prompt'), ((0xA8, 0xA0,), (12, 24), 'Prompt')),
    'EnergyToolboxScreen': (((0xA0,), (42, 155), 'Prompt'), ((0xAC, 0x9C,), (12, 4), 'Prompt'), ((0xAC, 0xA0,), (12, 24), 'Prompt')),
    'EventRuleDeleteScreen': (((0x9C,), (75, 125), 'Prompt'), ((0xA0,), (75, 174), 'Prompt')),
    'EventRuleScreen': (((0xA0,), (75, 174), 'Prompt'), ((0xA4,), (75, 125), 'Prompt'), ((0xBC,), (20, 51), 'TextBox'), ((0xC8, 0x9C,), (12, 4), 'Prompt'), ((0xC8, 0xA0,), (12, 24), 'Prompt')),
    'EventRulesScreen': (((0xB4, 0x9C,), (12, 4), 'Prompt'), ((0xB4, 0xA0,), (12, 24), 'Prompt')),
    'FixedPointKeypadScreen': (((0x9C,), (13, 31), 'EditField'),),
    'GdcAlertsScreen': (((0xA4, 0x9C,), (12, 4), 'Prompt'), ((0xA4, 0xA0,), (12, 24), 'Prompt')),
    'HomeScreen': (((0xB0, 0x9C,), (12, 4), 'Prompt'), ((0xB0, 0xA0,), (12, 24), 'Prompt')),
    'ImageSensorDongleScreen': (((0xA0, 0x9C,), (12, 4), 'Prompt'),),
    'ImageSensorScreen': (((0xD0, 0x9C,), (12, 4), 'Prompt'),),
    'ImageSensorsScreen': (((0xA4, 0x9C,), (12, 4), 'Prompt'), ((0xA4, 0xA0,), (12, 24), 'Prompt')),
    'MsgScreen': (((0xA8,), (184, 50), 'Prompt'), ((0xAC,), (184, 70), 'Prompt'), ((0xC4,), (20, 110), 'TextBox')),
    'MsgsFilterScreen': (((0xC4, 0x9C,), (12, 4), 'Prompt'), ((0xC4, 0xA0,), (12, 24), 'Prompt')),
    'MsgsScreen': (((0x148, 0x9C,), (12, 4), 'Prompt'), ((0x148, 0xA0,), (12, 24), 'Prompt')),
    'MsgsSortScreen': (((0xD8, 0x9C,), (12, 4), 'Prompt'), ((0xD8, 0xA0,), (12, 24), 'Prompt')),
    'NewCodeKeypadScreen': (((0x9C,), (13, 31), 'EditField'), ((0xA4, 0x9C,), (12, 4), 'Prompt')),
    'NewLockCodeKeypadScreen': (((0x9C,), (13, 31), 'EditField'), ((0xA4, 0x9C,), (12, 4), 'Prompt')),
    'NewLockCodePendingScreen': (((0xA0,), (20, 68), 'TextBox'), ((0xA4,), (20, 10), 'TextBox')),
    'NumericKeypadScreen': (((0x9C,), (13, 31), 'EditField'),),
    'PanelTestScreen': (((0x9C,), (20, 68), 'TextBox'), ((0xA0,), (20, 10), 'TextBox')),
    'PanelTestsScreen': (((0xC0, 0x9C,), (12, 4), 'Prompt'), ((0xC0, 0xA0,), (12, 24), 'Prompt')),
    'ReadyToArmScreen': (((0xB0, 0x9C,), (12, 4), 'Prompt'), ((0xB0, 0xA0,), (12, 24), 'Prompt')),
    'SceneDeleteScreen': (((0x9C,), (20, 68), 'TextBox'),),
    'SceneScreen': (((0xB0, 0x9C,), (12, 4), 'Prompt'), ((0xB0, 0xA0,), (12, 24), 'Prompt')),
    'ScenesScreen': (((0xC0, 0x9C,), (12, 4), 'Prompt'), ((0xC0, 0xA0,), (12, 24), 'Prompt')),
    'SecurityMenuScreen': (((0xC8, 0x9C,), (12, 4), 'Prompt'), ((0xC8, 0xA0,), (12, 24), 'Prompt')),
    'SensorsTestScreen': (((0x588, 0x9C,), (12, 4), 'Prompt'), ((0x588, 0xA0,), (12, 24), 'Prompt')),
    'ServicesScreen': (((0xB8, 0x9C,), (12, 4), 'Prompt'), ((0xB8, 0xA0,), (12, 24), 'Prompt')),
    'StatusBypassScreen': (((0xB0, 0x9C,), (12, 4), 'Prompt'), ((0xB0, 0xA0,), (12, 24), 'Prompt')),
    'SwitchActionScreen': (((0xA0,), (75, 52), 'TextBox'), ((0xC8, 0x9C,), (12, 4), 'Prompt'), ((0xC8, 0xA0,), (12, 24), 'Prompt')),
    'SystemHistoryFilterScreen': (((0xCC, 0x9C,), (12, 4), 'Prompt'), ((0xCC, 0xA0,), (12, 24), 'Prompt')),
    'SystemHistoryScreen': (((0xB0, 0x9C,), (12, 4), 'Prompt'), ((0xB0, 0xA0,), (12, 24), 'Prompt')),
    'TestConfirmationKeypadScreen': (((0x9C,), (13, 31), 'EditField'), ((0xA4, 0x9C,), (12, 4), 'Prompt')),
    'ThermostatActionScreen': (((0xAC,), (75, 122), 'Prompt'), ((0xB0,), (75, 104), 'Prompt'), ((0xBC,), (306, 122), 'Prompt'), ((0xC8,), (75, 51), 'TextBox'), ((0xD4,), (75, 173), 'Prompt'), ((0xD8,), (75, 155), 'Prompt'), ((0xF0,), (306, 173), 'Prompt'), ((0x4A8, 0x9C,), (12, 4), 'Prompt'), ((0x4A8, 0xA0,), (12, 24), 'Prompt')),
    'ToolboxScreen1': (((0xA0, 0x9C,), (12, 4), 'Prompt'), ((0xA0, 0xA0,), (12, 24), 'Prompt')),
    'UserScheduleScreen': (((0x9C,), (60, 152), 'TextBox'), ((0xC8, 0x9C,), (12, 4), 'Prompt'), ((0xC8, 0xA0,), (12, 24), 'Prompt')),
    'UserSchedulesScreen': (((0xB4, 0x9C,), (12, 4), 'Prompt'), ((0xB4, 0xA0,), (12, 24), 'Prompt')),
    'UsersScreen': (((0xA8, 0x9C,), (12, 4), 'Prompt'), ((0xA8, 0xA0,), (12, 24), 'Prompt')),
    'WeeklyUserScheduleScreen': (((0xB8,), (73, 165), 'Prompt'), ((0xBC,), (293, 165), 'Prompt'), ((0xC0, 0x9C,), (12, 4), 'Prompt'), ((0xC0, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveBasicDeviceScreen': (((0xA4,), (173, 116), 'Prompt'), ((0xA8, 0x9C,), (12, 4), 'Prompt'), ((0xA8, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveControllersScreen': (((0x460, 0x9C,), (12, 4), 'Prompt'), ((0x460, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveDevicesScreen': (((0xB0, 0x9C,), (12, 4), 'Prompt'), ((0xB0, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveHomeScreen': (((0xB8, 0x9C,), (12, 4), 'Prompt'), ((0xB8, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveRemoveFailedDevicesScreen': (((0x458, 0x9C,), (12, 4), 'Prompt'), ((0x458, 0xA0,), (12, 24), 'Prompt')),
    'DeleteUserScheduleScreen': (((0x9C,), (20, 68), 'TextBox'),),
    'ZWaveShiftControllerScreen': (((0x9C,), (20, 68), 'TextBox'),),
    'ZWaveUserDevicesScreen': (((0x454, 0x9C,), (12, 4), 'Prompt'), ((0x454, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveUserDevicesChildrenScreen': (((0xA4, 0x9C,), (12, 4), 'Prompt'), ((0xA4, 0xA0,), (12, 24), 'Prompt')),
}
SLOTS_E = {   # GC2E only, or different there
    'SecurityScreen': (((0x100, 0x9C,), (12, 4), 'Prompt'), ((0x100, 0xA0,), (12, 24), 'Prompt')),
    'AddRemoveDevicesScreen': (((0xB0,), (291, 223), 'TextBox'), ((0xB4,), (107, 239), 'Prompt'), ((0xC0,), (211, 220), 'TextBox'), ((0x568, 0x9C,), (12, 4), 'Prompt'), ((0x568, 0xA0,), (12, 24), 'Prompt')),
    'CodeScreen': (((0x9C,), (248, 32), 'Prompt'), ((0xAC,), (24, 96), 'TextBox'), ((0xC0,), (15, 95), 'TextBox'), ((0xC4,), (15, 190), 'Prompt'), ((0xC8,), (15, 163), 'Prompt'), ((0x11C, 0x9C,), (12, 4), 'Prompt')),
    'DoorLockScreen': (((0xB8,), (46, 176), 'Prompt'), ((0xE4, 0x9C,), (12, 4), 'Prompt'), ((0xE4, 0xA0,), (12, 24), 'Prompt')),
    'GarageDoorScreen': (((0xD4, 0x9C,), (12, 4), 'Prompt'), ((0xD4, 0xA0,), (12, 24), 'Prompt')),
    'MessageScreen': (((0xA0,), (20, 68), 'TextBox'), ((0xA4,), (20, 10), 'TextBox')),
    'SwitchScreen': (((0xC4,), (47, 71), 'Prompt'), ((0xD8, 0x9C,), (12, 4), 'Prompt'), ((0xD8, 0xA0,), (12, 24), 'Prompt')),
    'ThermostatScreen2': (((0xC8, 0x9C,), (12, 4), 'Prompt'), ((0xC8, 0xA0,), (12, 24), 'Prompt')),
    'ToolboxScreen2': (((0xA0, 0x9C,), (12, 4), 'Prompt'), ((0xA0, 0xA0,), (12, 24), 'Prompt')),
    'ToolboxScreen3': (((0xA8, 0x9C,), (12, 4), 'Prompt'), ((0xA8, 0xA0,), (12, 24), 'Prompt')),
    'UserScreen': (((0x9C,), (157, 164), 'Prompt'), ((0xD0, 0x9C,), (12, 4), 'Prompt'), ((0xD0, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveAdvancedToolboxScreen': (((0xA4, 0x9C,), (12, 4), 'Prompt'), ((0xA4, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveCheckNetworkScreen': (((0x9C,), (21, 117), 'TextBox'), ((0xA0,), (21, 149), 'TextBox'), ((0xA4,), (20, 10), 'TextBox')),
    'ZWaveLearnControllerScreen': (((0xA0,), (20, 69), 'TextBox'), ((0xA4,), (20, 10), 'TextBox')),
    'ZWaveRediscoverNetworkScreen': (((0x9C,), (20, 68), 'TextBox'),),
    'ZWaveRemoveDeviceConfirmationScreen': (((0x9C,), (20, 68), 'TextBox'),),
    'ZWaveS2DSKAuthScreen': (((0x9C,), (13, 33), 'EditField'), ((0xA0,), (245, 58), 'Prompt'), ((0xA4,), (245, 82), 'Prompt'), ((0xAC, 0x9C,), (12, 4), 'Prompt')),
    'ZWaveS2DisplayRequestScreen': (((0xA0,), (253, 62), 'Prompt'), ((0xA4,), (40, 85), 'Prompt'), ((0xA8,), (10, 175), 'Prompt'), ((0xAC,), (10, 150), 'Prompt'), ((0xB0, 0x9C,), (12, 4), 'Prompt'), ((0xB0, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveS2KeysRequestScreen': (((0xC0, 0x9C,), (12, 4), 'Prompt'), ((0xC0, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveToolboxScreen': (((0xA0, 0x9C,), (12, 4), 'Prompt'), ((0xA0, 0xA0,), (12, 24), 'Prompt')),
}
SLOTS_G = {   # GC2 1.19.4 only, or different there
    'AddRemoveDevicesScreen': (((0xAC,), (291, 223), 'TextBox'), ((0xB0,), (107, 239), 'Prompt'), ((0xBC,), (211, 220), 'TextBox'), ((0x560, 0x9C,), (12, 4), 'Prompt'), ((0x560, 0xA0,), (12, 24), 'Prompt')),
    'CodeScreen': (((0x9C,), (248, 32), 'Prompt'), ((0xAC,), (24, 96), 'TextBox'), ((0xC0,), (15, 95), 'TextBox'), ((0xC4,), (15, 190), 'Prompt'), ((0xC8,), (15, 163), 'Prompt'), ((0x110, 0x9C,), (12, 4), 'Prompt')),
    'DoorLockScreen': (((0xBC,), (46, 176), 'Prompt'),),
    'GarageDoorScreen': (((0xD0, 0x9C,), (12, 4), 'Prompt'), ((0xD0, 0xA0,), (12, 24), 'Prompt')),
    'MessageScreen': (((0x9C,), (20, 68), 'TextBox'), ((0xA0,), (20, 10), 'TextBox')),
    'SecurityScreen': (((0x100, 0x9C,), (12, 4), 'Prompt'), ((0x100, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveCheckNetworkScreen': (((0x9C,), (20, 10), 'TextBox'),),
    # no pointer to this one: last child, the one before it, its child
    'ZWaveRemoveDeviceConfirmationScreen': (((0x2C, 0x30, 0x2C), (20, 68), 'TextBox'),),
    'ZWaveLearnControllerScreen': (((0x9C,), (20, 69), 'TextBox'),),
    'SwitchScreen': (((0xC8,), (47, 71), 'Prompt'), ((0xD4, 0x9C,), (12, 4), 'Prompt'), ((0xD4, 0xA0,), (12, 24), 'Prompt')),
    'ThermostatScreen': (((0x108, 0x9C,), (12, 4), 'Prompt'), ((0x108, 0xA0,), (12, 24), 'Prompt')),
    'ToolboxScreen2': (((0x9C, 0x9C,), (12, 4), 'Prompt'), ((0x9C, 0xA0,), (12, 24), 'Prompt')),
    'ToolboxScreen3': (((0xA4, 0x9C,), (12, 4), 'Prompt'), ((0xA4, 0xA0,), (12, 24), 'Prompt')),
    'UserScreen': (((0x9C,), (169, 162), 'Prompt'), ((0xD0, 0x9C,), (12, 4), 'Prompt'), ((0xD0, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveAdvancedToolboxScreen': (((0x9C, 0x9C,), (12, 4), 'Prompt'), ((0x9C, 0xA0,), (12, 24), 'Prompt')),
    'ZWaveToolboxScreen': (((0x9C, 0x9C,), (12, 4), 'Prompt'), ((0x9C, 0xA0,), (12, 24), 'Prompt')),
}
CONTROL_SLOTS = {
    'AddDeviceControl': ((0x9C, (4, 3), 'Prompt'), (0xA0, (4, 23), 'Prompt'), (0xA4, (295, 3), 'Prompt'), (0xA8, (343, 3), 'Prompt'), (0xAC, (295, 23), 'Prompt')),
    'DeviceDiscoveredControl': ((0x9C, (342, 4), 'Prompt'), (0xA0, (4, 23), 'Prompt')),
    'ActionControl': ((0xA0, (42, 4), 'Prompt'), (0xA4, (339, 4), 'Prompt'), (0xA8, (42, 21), 'Prompt'), (0xAC, (8, 2), 'Icon')),
    'ActionTypeControl': ((0xA0, (339, 4), 'Prompt'), (0xA4, (5, 3), 'Icon'), (0xA8, (42, 0), 'TextBox')),
    'AssociationControl': ((0xA0, (8, 4), 'Prompt'), (0xA8, (8, 20), 'Prompt'), (0xAC, (212, 21), 'Prompt'), (0xB0, (302, 21), 'Prompt'), (0xB4, (302, 4), 'Prompt')),
    'AttributeControl': ((0x9C, (4, 2), 'Prompt'), (0xA0, (184, 2), 'Prompt')),
    'BypassControl': ((0xA0, (342, 4), 'Prompt'), (0xA4, (12, 0), 'TextBox')),
    'ChimeControl': ((0x9C, (7, 4), 'Prompt'), (0xA0, (7, 21), 'Prompt'), (0xA8, (341, 4), 'Prompt')),
    'ChimeSetupControl': ((0xA4, (46, 8), 'Prompt'), (0xA8, (344, 4), 'Prompt')),
    'DoorLockUserControl': ((0xA8, (74, 0), 'TextBox'), (0xAC, (209, 0), 'TextBox')),
    'EventControl': ((0xA0, (14, 3), 'Prompt'), (0xA4, (342, 4), 'Prompt'), (0xA8, (14, 23), 'Prompt')),
    'EventRuleControl': ((0xA0, (177, 4), 'Prompt'), (0xA4, (339, 4), 'Prompt'), (0xA8, (177, 21), 'Prompt')),
    'GdcAlertControl': ((0x9C, (14, 13), 'Prompt'),),
    'ImageSensorButton': ((0x9C, (7, 4), 'Prompt'), (0xA0, (88, 21), 'Prompt'), (0xA4, (339, 21), 'Prompt')),
    'MsgControl': ((0xA0, (7, 4), 'Prompt'), (0xA4, (7, 21), 'Prompt'), (0xAC, (339, 3), 'Prompt')),
    'PanelTestControl': ((0xA0, (339, 5), 'Prompt'), (0xA4, (25, 5), 'Prompt'), (0xAC, (25, 22), 'Prompt')),
    'RemoveDeviceControl': ((0x9C, (12, 0), 'TextBox'), (0xA0, (342, 4), 'Prompt')),
    'SceneControl': ((0xA0, (190, 4), 'Prompt'), (0xA4, (10, 0), 'TextBox')),
    'StatusBypassControl': ((0xA4, (12, 0), 'TextBox'),),
    'UserControl': {"E": ((0xB0, (81, 0), 'TextBox'), (0xB4, (306, 0), 'TextBox')),
        "G": ((0xB0, (81, 0), 'TextBox'), (0xB4, (318, 0), 'TextBox'))},
    'UserScheduleControl': ((0xA0, (339, 4), 'Prompt'), (0xA4, (43, 0), 'TextBox')),
    'ZWaveBasicDeviceButton': ((0xA0, (4, 3), 'Prompt'), (0xA4, (4, 23), 'Prompt'), (0xA8, (295, 3), 'Prompt'), (0xAC, (343, 3), 'Prompt'), (0xB0, (295, 23), 'Prompt')),
    'ZWaveDeviceButton': {"E": ((0xA0, (7, 4), 'Prompt'), (0xA4, (7, 21), 'Prompt'), (0xA8, (339, 4), 'Prompt'), (0xAC, (251, 21), 'Prompt'), (0xB0, (339, 21), 'Prompt')),
        "G": ((0x9C, (7, 4), 'Prompt'), (0xA0, (7, 21), 'Prompt'), (0xA4, (339, 4), 'Prompt'), (0xA8, (339, 21), 'Prompt'))},
    'ZWaveRemoveDeviceControl': ((0xA0, (7, 4), 'Prompt'), (0xA4, (7, 21), 'Prompt'), (0xA8, (308, 4), 'Prompt'), (0xAC, (339, 4), 'Prompt'), (0xB0, (308, 21), 'Prompt')),
    'ZoneTestControl': ((0xA0, (16, 3), 'Prompt'), (0xA4, (342, 4), 'Prompt'), (0xA8, (16, 23), 'Prompt')),
}

#: Row controls: {screen: (offset of the 3-pointer row array in the screen
#: object, row control class, x of the row, y of row 0, pitch)}.  A zero
#: pointer = no such row.  Same in both images.  For a screen without a plan
#: below, `row_slot_plan` reads the drawn rows through this.
ROW_ARRAYS = {
    "AlarmsScreen": (0xB0, "EventControl", 13, 55, 48),
    "AlertsScreen": (0xA8, "EventControl", 13, 55, 48),
    "SystemHistoryScreen": (0xA4, "EventControl", 13, 55, 48),
    "BypassScreen": (0xB0, "BypassControl", 13, 55, 48),
    "BypassedScreen": (0xA8, "BypassControl", 13, 55, 48),
    "StatusBypassScreen": (0xB4, "StatusBypassControl", 13, 55, 48),
    "MsgsScreen": (0xA4, "MsgControl", 13, 55, 48),
    "PanelTestsScreen": (0xB4, "PanelTestControl", 13, 55, 48),
    "SensorsTestScreen": (0xBC, "ZoneTestControl", 13, 55, 48),
    "UsersScreen": (0xAC, "UserControl", 13, 55, 48),
    "GdcAlertsScreen": (0xA8, "GdcAlertControl", 13, 55, 48),
    "UserSchedulesScreen": (0xA8, "UserScheduleControl", 13, 55, 48),
    "ScenesScreen": (0xB4, "SceneControl", 164, 49, 52),
    "SceneScreen": (0xA4, "ActionControl", 13, 55, 49),
    "ActionTypeScreen": (0xA8, "ActionTypeControl", 13, 55, 49),
    "EventRulesScreen": (0xA8, "EventRuleControl", 13, 55, 49),
    "AssociationsScreen": (0xB4, "AssociationControl", 13, 55, 48),
    "ChimeScreen": (0xA8, "ChimeControl", 13, 55, 48),
    "ZWaveUserDevicesScreen": (0xA4, "ZWaveDeviceButton", 13, 55, 48),
    "ZWaveDevicesScreen": (0xA4, "ZWaveBasicDeviceButton", 13, 55, 48),
    "ZWaveUserDevicesChildrenScreen": (0xA8, "ZWaveDeviceButton", 13, 55, 48),
    "ZWaveControllersScreen": (0xA4, "AddDeviceControl", 13, 55, 48),
    "ZWaveRemoveFailedDevicesScreen": (0x44C, "ZWaveRemoveDeviceControl",
                                       13, 55, 48),
    # one of three classes per row, and at another place in each image: only
    # `add_remove_plan` reads it
    "AddRemoveDevicesScreen": (None, "AddDeviceControl", 13, 55, 48),
}

#: Screens read through their own object (`object_plan`), and the widgets each
#: of them shows, hides or re-draws while it is up: (offset of the pointer to
#: it, kind, x, y).  The offsets are every one the class passes to SetVisible
#: or sets an icon through, the same in both images.  Kinds: B button, I icon,
#: C check box, S the dimmer slider.  The texts are in the SLOTS tables, the
#: rows in ROW_ARRAYS.
WATCH = {
    "ActionTypeScreen": (
        (0x9C, "B", 398, 153), (0xA0, "B", 398, 55),),
    "DoorLockActionScreen": (
        (0x9C, "B", 166, 218), (0xA4, "B", 13, 52), (0xA8, "B", 421, 52),
        (0xAC, "B", 68, 103), (0xB0, "I", 73, 111), (0xB4, "I", 109, 110),
        (0xBC, "I", 109, 110), (0xC0, "B", 246, 103), (0xC4, "I", 251, 111),
        (0xC8, "I", 287, 109), (0xD0, "I", 287, 109),),
    "EventRuleScreen": (
        (0xB0, "B", 13, 156), (0xB4, "B", 420, 156), (0xB8, "B", 166, 218),),
    "EventRulesScreen": (
        (0x9C, "B", 398, 55), (0xA0, "B", 398, 153),),
    "SceneScreen": (
        (0x9C, "B", 398, 153), (0xA0, "B", 398, 55),),
    "ScenesScreen": (
        (0x9C, "B", 398, 153), (0xA0, "B", 398, 49), (0xA8, "B", 13, 50),
        (0xAC, "B", 13, 154), (0xB0, "B", 13, 102),),
    "SwitchActionScreen": (
        (0x9C, "B", 165, 218), (0xA4, "B", 13, 52), (0xA8, "B", 421, 52),
        (0xC4, "S", 13, 154), (0xB0, "I", 16, 109), (0xBC, "I", 245, 109),),
    "ThermostatActionScreen": (
        (0x9C, "B", 189, 104), (0xA0, "B", 13, 104), (0xA4, "B", 244, 104),
        (0xA8, "I", 68, 102), (0xB4, "B", 165, 218), (0xB8, "I", 299, 102),
        (0xC0, "B", 13, 53), (0xC4, "B", 420, 53), (0xCC, "B", 13, 155),
        (0xD0, "I", 68, 153), (0xDC, "B", 189, 155), (0xE0, "B", 420, 104),
        (0xE4, "B", 244, 155), (0xE8, "B", 420, 155), (0xEC, "I", 299, 153),),
    "UserScheduleScreen": (
        (0xC4, "B", 166, 218), (0xA4, "I", 32, 95), (0xB0, "I", 178, 95),
        (0xBC, "I", 324, 95),),
    "UserSchedulesScreen": (
        (0x9C, "B", 398, 55), (0xA0, "B", 398, 153), (0xA4, "B", 241, 218),),
    "WeeklyUserScheduleScreen": (
        (0x9C, "C", 13, 61), (0xA0, "C", 105, 61), (0xA4, "C", 197, 61),
        (0xA8, "C", 289, 60), (0xAC, "C", 381, 60), (0xB0, "C", 150, 110),
        (0xB4, "C", 242, 110),),
    "ZWaveLearnControllerScreen": (),
    "ZWaveRediscoverNetworkScreen": (),
    "ZWaveS2KeysRequestScreen": (),
    "AlphaKeypadScreen": ((0x108, "I", 21, 114),),   # shift; PLANS does the rest
    "SceneDeleteScreen": (),
    "EventRuleDeleteScreen": (),
    "ActionDeleteScreen": (),
    "DayUserScheduleScreen": (),
    "DaysUserScheduleScreen": (),
    "DeleteUserScheduleScreen": (),
    "ZWaveCheckNetworkScreen": (),
    "ZWaveShiftControllerScreen": (),
    "ZWaveRemoveDeviceConfirmationScreen": (),
    "ZWaveS2DSKAuthScreen": (),
    "ZWaveS2DisplayRequestScreen": (),
}
#: ... and where the custom (1.24) image has more of them.
WATCH_E = {
    "ZWaveLearnControllerScreen": (
        (0x9C, "B", 13, 218), (0xA8, "B", 345, 218),),
    "ZWaveRediscoverNetworkScreen": (
        (0xA0, "B", 345, 218),),
    "ZWaveS2KeysRequestScreen": (
        (0xA0, "I", 35, 85), (0xA8, "I", 258, 85), (0xB0, "I", 35, 149),
        (0xB8, "I", 257, 149),),
}
#: The panel builds the first of these under the id of the second.
BUILT_AS = {"WeeklyUserScheduleScreen": "UserScheduleScreen"}
_KIND = {"B": "PegBitmapButton", "I": "PegIcon", "C": "PegCheckBox",
         "S": "ThinSliderControl"}
#: ... and those that change with nobody pressing anything.
CHANGING = frozenset((
    "ZWaveCheckNetworkScreen", "ZWaveLearnControllerScreen",
    "ZWaveRediscoverNetworkScreen", "ZWaveRemoveDeviceConfirmationScreen",
    "ZWaveShiftControllerScreen", "ZWaveS2KeysRequestScreen",
    "ZWaveS2DSKAuthScreen", "ZWaveS2DisplayRequestScreen"))

#: Run-time addresses per image.
ADDR = {
    "code_mode":     {"E": 0x0166A400, "G": 0x0163B094},
    "sys_state":     {"E": 0x01003418, "G": 0x01003418},
    "countdown":     {"E": 0x0166A080, "G": 0x0163AD18},   # guard; object +4
    "modem_table":   {"E": 0x0103C670, "G": 0x0103835C},   # pointer
    "users_scroll":  {"E": 0x0166C65C, "G": 0x0163D2AC},
    "user_id":       {"E": 0x01672694, "G": 0x016432A4},
    "new_code_stage": {"E": 0x01670AA0, "G": 0x016416D4},
    "zones":         {"E": 0x0166B934, "G": 0x0163C588},   # guard; object +4
    "stbyp_scroll":  {"E": 0x01670A14, "G": 0x01641648},   # +4 = filter byte
    "zone_status":   {"E": 0x0102ADAC, "G": 0x0102AA98},   # 0x4C per zone
    "alerts":        {"E": 0x0166A528, "G": 0x0163B1BC},   # guard; object +4
    "alert_recs":    {"E": 0x01028A84, "G": 0x01028770},   # 60 per record
    "alarms":        {"E": 0x0166A7A4, "G": 0x0163B438},   # guard; object +4
    "alarm_recs":    {"E": 0x01003518, "G": 0x01003518},   # 60 per record
    "history":       {"E": 0x016727E8, "G": 0x016433F0},   # guard; object +4
    "paneltest_scroll": {"E": 0x01670A58, "G": 0x0164168C},
    "paneltest_list": {"E": 0x01670A60, "G": 0x01641694},  # {array ptr, count}
    "msg_title":     {"E": 0x01670BB0, "G": 0x016417E0},   # wchar[100]
    "msg_body":      {"E": 0x01670C78, "G": 0x016418A8},   # wchar[400]
    "report_title":  {"E": 0x0166AC6C, "G": 0x0163B900},
    "report_body":   {"E": 0x0166AD34, "G": 0x0163B9C8},
    "numkey_title":  {"E": 0x01670ACC, "G": 0x016416FC},
    "alphakey_title": {"E": 0x01672038, "G": 0x01642C50},
    # {first row, filter list, title string id, 2nd title line string id}
    "zw_user":       {"E": 0x0166B094, "G": 0x0163BD28},
    "zw_ctl_scroll": {"E": 0x016725EC, "G": 0x016431FC},
    "zw_dev_scroll": {"E": 0x016725E8, "G": 0x016431F8},
    "zw_devices":    {"E": 0x0166B150, "G": 0x0163BDA4},   # {count, nodes...}
    "zw_mode":       {"E": 0x016721D0, "G": 0x01642DE8},   # 5 add, 6 remove
    "zw_assoc":      {"E": 0x01671C30, "G": 0x01642848},   # {state, first row}
}
#: Literal-pool word holding each address, for `verify_image`: the pool belongs
#: to the routine the address was read from (e.g. the list's refresh routine,
#: i.e. the caller of the row control's constructor).  To derive them for
#: another build, find that routine the same way and read its literal.
ANCHORS = {
    "code_mode": {"E": 0x302EB0, "G": 0x350C78},
    "sys_state": {"E": 0x30CAA8, "G": 0x35A838},
    "countdown": {"E": 0x2F0E68, "G": 0x33FD38},
    "modem_table": {"E": 0x3810A0, "G": 0x3BF3DC},
    "users_scroll": {"E": 0x356678, "G": 0x39891C},
    "user_id": {"E": 0x3E70C0, "G": 0x420F54},
    "new_code_stage": {"E": 0x377D80, "G": 0x3B6300},
    "zones": {"E": 0x351C18, "G": 0x394C50},
    "stbyp_scroll": {"E": 0x36B7E4, "G": 0x3AA044},
    "zone_status": {"E": 0x35105C, "G": 0x394094},
    "alerts": {"E": 0x30B9F8, "G": 0x359784},
    "alert_recs": {"E": 0x30B9F4, "G": 0x359780},
    "alarms": {"E": 0x30D434, "G": 0x35B1BC},
    "alarm_recs": {"E": 0x30D41C, "G": 0x35B1A4},
    "history": {"E": 0x40FBFC, "G": 0x44934C},
    "paneltest_scroll": {"E": 0x3725A4, "G": 0x3B0BB4},
    "paneltest_list": {"E": 0x373C8C, "G": 0x3B227C},
    "msg_title": {"E": 0x37E424, "G": 0x3BC8D4},
    "msg_body": {"E": 0x37E428, "G": None},
    "report_title": {"E": 0x30DC2C, "G": 0x35B9B4},
    "report_body": {"E": 0x30DC30, "G": 0x35B9B8},
    "numkey_title": {"E": 0x379394, "G": 0x3B7914},
    "alphakey_title": {"E": 0x3BC384, "G": 0x3F79C4},
    "zw_user": {"E": 0x332170, "G": 0x37F44C},
    "zw_ctl_scroll": {"E": 0x3DEB48, "G": 0x418C84},
    "zw_dev_scroll": {"E": 0x3DC788, "G": 0x4168C4},
    "zw_devices": {"E": 0x34FFA0, "G": 0x39232C},
    "zw_mode": {"E": 0x3BE904, "G": 0x3F9F5C},
    "zw_assoc": {"E": 0x3B59AC, "G": 0x3F1040},
}


def verify_image(image, tag):
    """[names whose literal is not where it should be]; [] = this image."""
    bad = []
    for n, a in ANCHORS.items():
        at = a[tag]
        if at is None:
            continue
        if at + 4 > len(image) or \
                struct.unpack_from("<I", image, at)[0] != ADDR[n][tag]:
            bad.append(n)
    return bad


def image_tag(image):
    for t in ("E", "G"):
        if not verify_image(image, t):
            return t
    return None


# ---------------------------------------------------------------- plumbing
class Env:
    """What a plan may use besides memory.

    tag       "E" / "G"
    image     flash image bytes (only the modem plan reads it)
    zone_name f(zone index) -> spoken name, "" = zone has no name,
              None = not known here
    word      f(vocabulary word id) -> text or None (history rows)
    users     set of used user slots 1..64 (`users` census), or None
    dmy       True when the panel's locale prints dd.mm.yyyy / 24 h
    string    f(string id) -> text or None
    vtables   {PegPrompt / PegTextBox / PegEditField: vtable word}
    partial   what a plan has so far, for the caller to show meanwhile
    """
    partial = None
    vtables = {}
    string = staticmethod(lambda i: None)

    def __init__(self, tag, image=b"", zone_name=None, word=None, users=None,
                 dmy=False):
        self.tag, self.image, self.users, self.dmy = tag, image, users, dmy
        self.zone_name = zone_name or (lambda z: None)
        self.word = word or (lambda w: None)

    def a(self, name):
        return ADDR[name][self.tag]


class Result:
    """text {(x, y): str|None}; rows = rows drawn, count = list length,
    offset = first row shown (each None when it does not apply/is unknown).

    A plan that reads everything itself sets `own`, and may add
      look   [per row: {"control": class, "plate"/"icon"/"back": bitmap id,
              "hide": origins, "move"/"widen": {origin: pixels}}]
      shown  {member offset of a widget in the screen object: on the glass?}
      faces  {member offset of a button: bitmap id of its face}
      dead   member offsets of buttons that are there but do nothing"""
    own = False

    def __init__(self, text=None, rows=None, count=None, offset=None):
        self.text = text if text is not None else {}
        self.rows, self.count, self.offset = rows, count, offset
        self.look, self.shown, self.faces, self.dead = [], {}, {}, set()


PENDING = object()


def run(plan, raw):
    """Drive one plan with raw(addr, n).  PENDING, None (layout not
    recognised) or a Result."""
    try:
        want = next(plan)
        while True:
            b = _fetch(want, raw)
            if b is None:
                return PENDING
            want = plan.send(b)
    except StopIteration as e:
        return e.value


def _fetch(want, raw):
    """One wanted (addr, n), or a tuple of wants: all asked for, None until
    all are in."""
    if isinstance(want[0], int):
        return raw(*want)
    got = [_fetch(w, raw) for w in want]
    return None if any(b is None for b in got) else got


def side_by_side(plans, raw):
    """Run several plans as far as `raw` allows.  True when all are done.
    Nearby blocks they need at the same time then come in one read."""
    return all([run(p, raw) is not PENDING for p in plans])


# ---------------------------------------------------------- pure decoders
def u32s(b):
    return struct.unpack("<%dI" % (len(b) // 4), b[:len(b) // 4 * 4])


def wide(b):
    """UTF-16 text up to its terminator; None if there is none in `b` or a
    character that these screens never show."""
    out = []
    for (c,) in struct.iter_unpack("<H", b[:len(b) & ~1]):
        if c == 0:
            return "".join(out)
        if not (32 <= c < 0x250 or c in (10, 13)):
            return None
        out.append(chr(c))
    return None


def ascii_z(b):
    """NUL-terminated 8-bit text, else None."""
    i = b.find(b"\0")
    if i < 0 or any(not 32 <= c < 127 for c in b[:i]):
        return None
    return b[:i].decode("ascii")


def _bcd(v, lo, hi):
    if v >> 4 > 9 or v & 15 > 9:
        return None
    n = (v >> 4) * 10 + (v & 15)
    return n if lo <= n <= hi else None


def stamp(tim, dat, dmy=False):
    """The two BCD RTC words {time, date} (record +4/+8, or +0x10/+0x14 for an
    acknowledge) -> "mm-dd-yy h:mm am"."""
    if tim >> 24 or dat >> 24:
        return None
    y, mo, d = (_bcd(dat >> 16 & 255, 0, 99), _bcd(dat >> 8 & 255, 1, 12),
                _bcd(dat & 255, 1, 31))
    h, mi = _bcd(tim >> 16 & 255, 0, 23), _bcd(tim >> 8 & 255, 0, 59)
    if None in (y, mo, d, h, mi) or _bcd(tim & 255, 0, 59) is None:
        return None
    if dmy:
        return "%02d.%02d.%d %02d:%02d" % (d, mo, 2000 + y, h, mi)
    return "%02d-%02d-%02d %d:%02d %s" % (mo, d, y, h % 12 or 12, mi,
                                          "pm" if h >= 12 else "am")


def scroll(off, count):
    """What the refresh routine does to the offset: max(0, min(off, n-1))."""
    if off >= 0x80000000:
        off = 0
    return max(0, min(off, count - 1))


def zone_label(z, env):
    """0x00351AD0 (E) without the status suffix: the zone's words, or the
    default the panel makes up for a zone without a name."""
    n = env.zone_name(z)
    if n is None or n:
        return n
    if z == 0:
        return "Console"
    if 49 <= z <= 50:
        return "Wired sensor %d" % (z - 48)
    if 51 <= z <= 58:
        return "Keyfob %d" % (z - 50)
    if 59 <= z <= 62:
        return "Keypad %d" % (z - 58)
    if 1 <= z <= 74:
        return "Zone %d" % z
    return None


def zone_suffix(st):
    """0x00351D38 (E): the "(open, low battery)" tail from a zone status
    record's bytes +0x20..+0x3C (`st` = 0x1D bytes read at +0x20)."""
    if len(st) < 0x1D or max(st[0:5]) > 1 or st[0x1C] > 1:
        return None
    w = [t for b, t in zip(st, ("open", "tampered", "loss of supervision",
                                "low battery")) if b]
    if st[4]:
        w.append("bypassed at device")
    elif st[0x1C]:
        w.append("bypassed")
    return " (%s)" % ", ".join(w) if w else ""


def user_label(u):
    """0x00358774 (E): how history names a user id."""
    fixed = {0: "Anonymous User", 1: "Master User", 8: "Duress User",
             0x41: "Installer", 0x42: "corporate installer", 0xFF: "DVT"}
    if u in fixed:
        return fixed[u]
    if 1 <= u <= 0x40:
        return "User %d" % u
    if 0x33 <= u <= 0x3A:                 # unreachable (<= 0x40), as in code
        return "Keyfob %d" % (u - 0x32)
    return "unknown"


ALERT_TYPES = (
    "Panel Tamper", "AC Loss", "Low Battery", "Panel Siren Tamper",
    "Loss of Smoke Supervision", "Loss of CO Supervision",
    "Loss of Sensor Supervision", "Low Battery", "Day Zone",
    "Phone Line Failure", "Tamper", "Phone Line Communication Failure",
    "Cell Phone Communication Failure", "Sensor Receiver Loss of Supervision",
    "RF Jam", "Radio Modem Network Failure", "Loss of Transceiver Supervision",
    "Loss of Keypad A/C Power", None, "Network Failure", "Loss of supervision",
    "Remote Device AC LOSS", "Remote Device RF JAM")

ALARM_TYPES = (
    "Not Used", "Exit / Entry #1", "Exit / Entry #2", "Perimeter",
    "Interior Follower", "Day Zone", "24-hour Silent Alarm",
    "24-hour Audible Alarm", "24-hour Auxilliary Alarm", "24-hour Fire",
    "Interior with Delay", "24-hour Carbon Monoxide",
    "24-hour Fire with Verify", "No Response", "Silent Burglary",
    "Exit Error", "Tamper", "Siren Supervision", "Police", "Fire",
    "Emergency", "User Duress", "Tamper", None, None, None, "RF Jam",
    "Police")

HISTORY_FILTERS = ("alarms", "alerts", "arms / disarms", "bypasses")
_SYSTEM_EVENTS = {
    6: "Periodic system test", 13: ("System disarmed by",),
    14: ("System armed by",), 23: ("Remote user started by",),
    24: "Remote user terminated", 25: ("PCD session started by",),
    26: "PCD session terminated", 28: "Walk test started",
    29: "Walk test terminated", 32: "Programming mode started",
    33: "Programming mode terminated"}
_BYPASS_HOW = {0: "None", 1: "Normally", 2: "Manually", 3: "Forced",
               4: "Forced"}


def history_line(rec, word):
    """Line 1 of a history row from its 68-byte record (0x0040E814 E /
    0x00448024 G)."""
    w = u32s(rec)
    code, d1, d2 = w[3] & 0xFFFFFF, w[4], w[5]

    def zone():
        out = []
        for (i,) in struct.iter_unpack("<H", rec[0x18:0x44]):
            if i in (0, 1):
                break
            t = word(i)
            if t is None:
                return None
            out.append(t)
        return " ".join(out) or "<unnamed zone>"

    def alert():
        t = d1 & 0xFFFF
        return ALERT_TYPES[t] if t < len(ALERT_TYPES) else None

    def alarm():
        t = d1 & 0xFFFF
        return ALARM_TYPES[t] if t < len(ALARM_TYPES) else None

    def join(head, sep, *parts):
        return None if None in parts else head + sep + ", ".join(parts)

    if code == 2:
        e = _SYSTEM_EVENTS.get(d1)
        if e is not None:
            return e if isinstance(e, str) else e[0] + " " + user_label(d2)
    elif code == 0x48:
        return join("Alarm triggered:" if d2 & 0xFFFF else "Alarm cleared:",
                    " ", zone(), alarm())
    elif code == 0x4C:
        return join("Alarm triggered:", " ", zone(), alarm())
    elif code in (0x4A, 0x4B):
        head = ("Alert restored:" if code == 0x4B else
                "Alert triggered:" if d2 else "Alert cleared:")
        if d1 & 0xFFFF in (0, 3):
            return join(head, " ", alert())
        return join(head, " ", zone(), alert())
    elif code == 0x51:
        how = _BYPASS_HOW.get(d2 >> 16)
        z = zone()
        if how is None or z is None:
            return None
        return "%s (%s) by: %s: %s" % (
            "Zone bypassed" if d2 & 0xFFFF else "Zone unbypassed", how,
            user_label(d1 >> 16), z)
    elif code == 0x8A:
        return "User database updated by " + user_label(d2)
    elif code == 0xEE:
        z = zone()
        return z and "%s (at device) : %s" % (
            "Zone bypassed" if d2 & 0xFFFF else "Zone unbypassed", z)
    elif code == 0xF9:
        return "Maximum Failed User Code Entry Lockout"
    elif code == 0xFB:
        return "Preventions of setting overridden by " + user_label(d2)
    elif code == 0xFC:
        return join("First zone to alarm was zone", " ", zone())
    elif code == 0x100:
        return "EN50131 exit error, system failed to arm"
    elif code == 0x119:
        return None                       # needs a call (0x00010C98); unknown
    return "<internal event %d( %d, %d)>" % tuple(
        v - (1 << 32) if v >> 31 else v for v in (w[3], d1, d2))


# ------------------------------------------------------------------ plans
def _event_row(k, no, line1, line2):
    y = 55 + 48 * k
    return {(27, y + 3): line1, (355, y + 4): "%d" % no, (27, y + 23): line2}


def alerts_plan(obj, env):
    """Arrival 2 + rows: list, scroll, one 60-byte record per row.  Press: the
    scroll word and whatever records are new."""
    a = env.a("alerts")
    g, new, n = u32s((yield (a, 0xC)))
    if g != 1 or n > 150 or new > n:
        return None
    r = Result({(12, 4): "Alerts",
                (12, 24): "%s, %s" % (
                    "The system has new alerts (%d)" % new if new else
                    "The system has no new alerts",
                    "acknowledged alerts (%d)" % (n - new) if n - new else
                    "no acknowledged alerts")}, 0, n)
    r.offset = scroll(u32s((yield (obj + 0xB4, 4)))[0], n)
    r.rows = min(3, n - r.offset)
    if r.rows <= 0:
        r.rows = 0
        return r
    ix = u32s((yield (a + 4 + 0xC + 4 * r.offset, 4 * r.rows)))
    for k, i in enumerate(ix):
        no = r.offset + k + 1
        if i >= 150:
            r.text.update(_event_row(k, no, None, None))
            continue
        b = yield (env.a("alert_recs") + 60 * i, 0x30)
        w = u32s(b)
        typ, acked, zone = w[9], b[0x2D], b[0x2E]
        t = ALERT_TYPES[typ] if typ < len(ALERT_TYPES) else None
        who = "Go!Bridge" if typ in (0x13, 0x14) else zone_label(zone, env)
        when = stamp(w[1], w[2], env.dmy)
        if when and acked:
            when2 = stamp(w[4], w[5], env.dmy)
            when = when2 and "%s, Acknowledged %s" % (when, when2)
        r.text.update(_event_row(
            k, no, None if None in (t, who) else who + ": " + t, when))
    return r


def alarms_plan(obj, env):
    """As alerts_plan, plus the system state word that picks which of the two
    alarm lists is shown (armed: this arming's; else the memory)."""
    st = yield (env.a("sys_state"), 0x40)
    state = u32s(st)[0]
    armed = state in (4, 5, 6) or (state == 7 and st[0x3E] != 0)
    a = env.a("alarms")
    if u32s((yield (a, 4)))[0] != 1:
        return None
    lst = a + 4 + (4 if armed else 0x264)
    new, n = u32s((yield (lst + 0x258, 8)))
    if n > 150 or new > n:
        return None
    r = Result({(12, 24): "%s, %s" % (
        "The system has new alarms (%d)" % new if new else
        "The system has no new alarms",
        "acknowledged alarms (%d)" % (n - new) if n - new else
        "no acknowledged alarms")}, 0, n)
    r.offset = scroll(u32s((yield (obj + 0xBC, 4)))[0], n)
    r.rows = max(0, min(3, n - r.offset))
    if not r.rows:
        return r
    ix = u32s((yield (lst + 4 * r.offset, 4 * r.rows)))
    for k, i in enumerate(ix):
        if i >= 150:
            r.text.update(_event_row(k, r.offset + k + 1, None, None))
            continue
        b = yield (env.a("alarm_recs") + 60 * i, 0x30)
        w = u32s(b)
        typ, zone, acked = w[9], b[0x2D], b[0x2E]
        t = ALARM_TYPES[typ] if typ < len(ALARM_TYPES) else None
        who = zone_label(zone, env)
        when = stamp(*((w[4], w[5]) if acked else (w[1], w[2])), env.dmy)
        r.text.update(_event_row(
            k, r.offset + k + 1, None if None in (t, who) else t + ": " + who,
            when and ("Acknowledged " if acked else "Occurred ") + when))
    return r


def history_plan(obj, env):
    """3 reads: {guard, count, filters}, scroll, and one block holding the
    three visible 68-byte records (they are consecutive).  A press needs the
    scroll word and that one block."""
    a = env.a("history")
    g, n, mask = u32s((yield (a, 0xC)))
    if g != 1 or n > 4096 or mask & ~0xF:
        return None
    r = Result({(12, 4): "System History: %d events" % n,
                (12, 24): "Filters: " + ", ".join(
                    t for i, t in enumerate(HISTORY_FILTERS) if mask >> i & 1)},
               0, n)
    r.offset = scroll(u32s((yield (obj + 0xB4, 4)))[0], n)
    r.rows = max(0, min(3, n - r.offset))
    if not r.rows:
        return r
    first = n - r.offset - r.rows                 # newest record is last
    b = yield (a + 4 + 8 + 68 * first, 68 * r.rows)
    for k in range(r.rows):
        rec = b[68 * (r.rows - 1 - k):][:68]
        w = u32s(rec)
        r.text.update(_event_row(k, r.offset + k + 1,
                                 history_line(rec, env.word),
                                 stamp(w[1], w[2], env.dmy)))
    return r


def _zone_rows(env, off, coll, count, suffix):
    ix = u32s((yield (coll + 4 + 4 * off, 4 * min(3, count - off))))
    out = []
    for z in ix:
        t = zone_label(z, env) if z < 75 else None
        if t is not None and suffix:
            s = zone_suffix((yield (env.a("zone_status") + 0x4C * z + 0x20,
                                    0x1D)))
            t = None if s is None else t + s
        out.append(t)
    return out


def _bypassed_title(n):
    return ("There is 1 bypassed sensor." if n == 1 else
            "There are %d bypassed sensors." % n)


def bypass_plan(obj, env, coll_off=0xBE0, scroll_off=0xBC, bypassed=False):
    """2 reads + the visible zone indexes + one 0x1D status block a row."""
    coll = env.a("zones") + 4 + coll_off
    n, = u32s((yield (coll, 4)))
    if n > 75:
        return None
    r = Result({(12, 4): "Bypassed Sensors" if bypassed else "Bypass",
                (12, 24): _bypassed_title(n) if bypassed else
                "Fix or Bypass these sensors."}, 0, n)
    r.offset = scroll(u32s((yield (obj + scroll_off, 4)))[0], n)
    r.rows = max(0, min(3, n - r.offset))
    if r.rows:
        rows = yield from _zone_rows(env, r.offset, coll, n, True)
        for k, t in enumerate(rows):
            r.text[(25, 55 + 48 * k)] = t
            r.text[(355, 59 + 48 * k)] = "%d" % (r.offset + k + 1)
    return r


def bypassed_plan(obj, env):
    return bypass_plan(obj, env, 0x390, 0xB4, True)


def status_bypass_plan(obj, env):
    """One read for scroll + filter, the bypassed count, the list count, the
    indexes and a status block a row.  The panel builds the "open, tampered"
    suffix only when the zone's own-bypass byte (+0x24) is set."""
    b = yield (env.a("stbyp_scroll"), 5)
    if b[4] > 1:
        return None
    base = env.a("zones") + 4
    byp, = u32s((yield (base + 0x4C0, 4)))
    coll = base + (0x4C0 if b[4] else 0x5F0)
    n, = u32s((yield (coll, 4)))
    if n > 75 or byp > 75:
        return None
    r = Result({(12, 4): "Bypassed Sensors", (12, 24): _bypassed_title(byp)},
               0, n)
    r.offset = scroll(u32s(b)[0], n)
    r.rows = max(0, min(3, n - r.offset))
    if r.rows:
        ix = u32s((yield (coll + 4 + 4 * r.offset, 4 * r.rows)))
        for k, z in enumerate(ix):
            t = zone_label(z, env) if z < 75 else None
            if t is not None:
                st = yield (env.a("zone_status") + 0x4C * z + 0x20, 0x1D)
                s = zone_suffix(st) if st[4] else ""
                t = None if s is None else t + s
            r.text[(25, 55 + 48 * k)] = t
    return r


def ready_to_arm_plan(obj, env):
    n, = u32s((yield (env.a("zones") + 4 + 0x390, 4)))
    if n > 75:
        return None
    return Result({(12, 4): "Ready to Arm" +
                   (" (sensors bypassed)" if n else "")}, count=n)


ZONETEST_STATE = ("sensor has not been triggered", "sensor has a weak signal",
                  "sensor was triggered")


def sensors_test_plan(obj, env):
    """2 reads: the counters and the three visible 16-byte entries."""
    off, ok, trig, zones, n, bridge = u32s((yield (obj + 0x58C, 0x18)))
    if n > 76 or ok > n or trig > n or bridge & 0xFF > 1:
        return None
    r = Result({}, 0, n)
    if n:
        r.text[(12, 24)] = (
            "Test successfully completed." if ok == n else
            "Test failing: Retry failed sensors or press OK." if trig == n
            else "Walk to and trigger each sensor.")
    r.offset = scroll(off, n)
    r.rows = max(0, min(3, n - r.offset))
    if not r.rows:
        return r
    b = yield (obj + 0xC8 + 16 * r.offset, 16 * r.rows)
    for k in range(r.rows):
        state, zone, _sig, _t = u32s(b[16 * k:16 * k + 16])
        y = 55 + 48 * k
        if zone == 0:
            name = "Go!Bridge" if bridge & 0xFF else None
        else:
            name = zone_label(zone, env)
        r.text[(29, y + 3)] = name
        r.text[(355, y + 4)] = "%d" % (r.offset + k + 1)
        r.text[(29, y + 23)] = (ZONETEST_STATE[state] if state < 3 else None)
    return r


def users_plan(obj, env):
    """One read; the slot labels come from the `users` census."""
    off, = u32s((yield (env.a("users_scroll"), 4)))
    off = off - (1 << 32) if off >> 31 else off
    if abs(off) > 1024:                  # it wraps, so it is never far out
        return None
    off %= 64
    u = env.users
    r = Result({(12, 4): "User Management",
                (12, 24): None if u is None else
                "%d of 64 in use" % len(u)}, 3, 64, off)
    for k in range(3):
        n = (off + k) % 64 + 1
        r.text[(94, 55 + 48 * k)] = (
            "duress user" if n == 8 else None if u is None else
            "add user %d" % n if n not in u else
            "master user" if n == 1 else "user %d" % n)
    return r


def user_plan(obj, env):
    """One read for the title; the code box is SLOTS (0x9C)."""
    u, = u32s((yield (env.a("user_id"), 4)))
    return Result({(12, 4): user_label(u) if 1 <= u <= 64 else None})


CODE_PROMPTS = {
    0: "Enter your code to arm the system.",
    1: "Enter your code to bypass the sensor(s).",
    2: "Enter master code to setup chimes.",
    5: "Enter master code to access Go!Bridge test",
    6: "Enter master code to access Cell Phone Test.",
    7: "Enter installer code to access Installer Toolbox.",
    8: "Enter master code to manage lock codes.",
    9: "Enter your code to access confidential messages.",
    10: "Enter master code to access Telephone Test.",
    11: "Enter your code to bypass / unbypass zones.",
    13: "Enter your code to access services.",
    14: "Enter your code to access System Test.",
    15: "Enter your code.",
    16: "Enter your code to access the Toolbox.",
    17: "Enter your code to manage users.",
    18: "Enter installer code to access advanced Z-Wave tools.",
    20: "Enter your code.", 21: "Enter your code.", 22: "Enter your code.",
    23: "Enter your code."}
#: digits typed so far: (offset of the count, most the buffer holds).  The
#: digits themselves sit just BELOW the count: do not widen this downwards.
CODE_COUNT = {"E": (0xE4, 6), "G": (0xE0, 4)}


def code_mask(b, tag):
    n, = u32s(b[:4])
    return "*" * n if n <= CODE_COUNT[tag][1] else None


def countdown_text(b):
    """{guard, total s, left s} -> "mm:ss"."""
    g, total, left = u32s(b[:12])
    if g != 1 or not 0 < left <= 5999 or left > total:
        return None
    return "%02d:%02d" % (left // 60, left % 60)


def code_plan(obj, env):
    """Arrival: mode + count (state word and countdown too when disarming).
    Each key press: the 4-byte count alone (`code_mask`)."""
    w = u32s((yield (env.a("code_mode"), 0xC)))
    t = Result({(12, 4): CODE_PROMPTS.get(w[0])})
    off, _ = CODE_COUNT[env.tag]
    t.text[(248, 32)] = code_mask((yield (obj + off, 4)), env.tag)
    if w[0] == 3:
        st, = u32s((yield (env.a("sys_state"), 4)))
        t.text[(12, 4)] = {
            4: "Enter your code to disarm the system.",
            5: "Enter your code to disarm the system.",
            6: "Enter your code to disarm the system.",
            7: "Enter your code to silence alarm."}.get(st)
        if st == 4:
            t.text[(64, 188)] = countdown_text(
                (yield (env.a("countdown"), 0xC)))
    if w[2] & 0xFF:                               # lockout: other text rules
        t.text[(12, 4)] = None
    return t


def arming_plan(obj, env):
    return Result({(64, 188): countdown_text(
        (yield (env.a("countdown"), 0xC)))})


def new_code_plan(obj, env):
    """Title only (1 read); the entry field is SLOTS (0x9C)."""
    s, = u32s((yield (env.a("new_code_stage"), 4)))
    if s > 1:
        return Result({(12, 4): None})
    d = 4
    if env.tag == "E":
        d = (yield (0x7F1391, 1))[0] * 2 + 4
        if d not in (4, 6):
            return Result({(12, 4): None})
    return Result({(12, 4): (
        "Enter a new user code (%d digits)", "Enter the new user code again to "
        "confirm (%d digits)")[s] % d})


def static_plan(*parts):
    """Text kept in static wchar buffers: one read each, constant until the
    screen is left.  parts = (address name, origin, bytes)."""
    def plan(obj, env):
        r = Result({})
        for name, origin, n in parts:
            r.text[origin] = None
            for m in dict.fromkeys((min(n, 0x60), n)):
                r.text[origin] = wide((yield (env.a(name), m)))
                if r.text[origin] is not None:
                    break
        return r
    return plan


#: the keys' prompts in the order the panel fills them in
ALPHA_KEYS = ((10, 65),) + tuple((x, 65) for x in range(56, 425, 46)) + tuple(
    (x, 111) for x in range(56, 425, 46)) + (
    (102, 157), (148, 157), (194, 157), (240, 158), (286, 157), (332, 158),
    (378, 157))


def alpha_plan(obj, env):
    """The keys are the characters of one string: abc, ABC, 123, ()[]."""
    r = Result({(12, 4): None})
    r.text[12, 4] = wide((yield (env.a("alphakey_title"), 0x60)))
    w = u32s((yield (obj + 0x114, 0x20)))
    mode, keys = w[0], w[4:8]
    if mode > 3:
        return None
    t = wide((yield (keys[mode], 0x40)))
    if t is None:
        return None
    r.text.update(zip(ALPHA_KEYS, t[:26].ljust(26, "\0").replace("\0", " ")))
    r.text[10, 164] = env.string(
        0xE1 if mode > 1 else {"E": 0x5F1, "G": 0x5A9}[env.tag])
    return r


PANEL_TEST_STATE = ("test has not been performed", "test passed",
                    "test failed")


def panel_tests_plan(obj, env):
    """Titles/results; the row names stay with ROW_ARRAYS (they are fixed for
    a given row number, so they are worth reading once)."""
    off, = u32s((yield (env.a("paneltest_scroll"), 4)))
    ok, n, done = u32s((yield (obj + 0xC4, 0xC)))
    if n > 16 or ok > n or done > n:
        return None
    r = Result({(12, 4): "System Test: Console", (12, 24): (
        "Test successfully completed." if ok == n else
        "Test failing: Retry failed tests or press OK." if done == n else
        "Push each button to perform its test.")}, 0, n)
    # this list is NOT clamped by the panel: past the end it draws no rows
    r.offset = off
    r.rows = max(0, min(3, n - off)) if off < n else 0
    if r.rows:
        arr, cnt = u32s((yield (env.a("paneltest_list"), 8)))
        if cnt != n or not 0x01600000 <= arr < 0x02000000:
            return None
        ptrs = u32s((yield (arr + 4 * off, 4 * r.rows)))
        for k, p in enumerate(ptrs):
            y = 55 + 48 * k
            r.text[(352, y + 5)] = "%d" % (off + k + 1)
            r.text[(38, y + 22)] = None
            if 0x01600000 <= p < 0x02000000:
                s, = u32s((yield (p + 0x194, 4)))
                r.text[(38, y + 22)] = (PANEL_TEST_STATE[s] if s < 3 else None)
    return r


def msgs_plan(obj, env):
    n, unread, emerg, urgent = u32s((yield (obj + 0xB0, 0x10)))
    if n > 32 or max(unread, emerg, urgent) > n:
        return None
    return Result({(12, 4): "Messages", (12, 24):
                   "%d message(s), %d unread, %d emergency, %d urgent"
                   % (n, unread, emerg, urgent)}, count=n)


# ---- radio modem: the values come from the modem driver's getter functions
class _Stop(Exception):
    pass


def arm_getter(fetch, pc):
    """Run one tiny leaf getter.  A generator: yields (addr, n) for memory,
    returns r0, or None for any instruction outside the handful these use.
    `fetch(addr)` gives an instruction/flash word or None."""
    r = [0] * 16
    z = c = nflag = v = 0
    for _ in range(40):
        w = fetch(pc)
        if w is None:
            return None
        cond, nxt = w >> 28, pc + 4
        ok = {0: z, 1: not z, 2: c, 3: not c, 8: c and not z,
              9: (not c) or z, 10: nflag == v, 11: nflag != v,
              12: not z and nflag == v, 13: z or nflag != v,
              14: True}.get(cond)
        if ok is None:
            return None
        if not ok:
            pc = nxt
            continue
        op = w & 0x0FFFFFFF
        if op == 0x012FFF1E:                                      # bx lr
            return r[0]
        if op >> 16 in (0x92D, 0x8BD):                  # push / pop
            if op >> 16 == 0x8BD and op & 0x8000:
                return None
            if op & 0xFF:                               # only r8..lr allowed
                return None
        elif op >> 24 == 0xA:                                     # b
            o = op & 0xFFFFFF
            nxt = pc + 8 + 4 * (o - (1 << 24) if o >> 23 else o)
        elif op >> 24 == 5 and op >> 20 & 1 and not op >> 21 & 1:  # ldr[b]
            rn, rd, imm = op >> 16 & 15, op >> 12 & 15, op & 0xFFF
            n = 1 if op >> 22 & 1 else 4
            a = (pc + 8 if rn == 15 else r[rn]) + (imm if op >> 23 & 1
                                                   else -imm)
            if rd == 15:
                return None
            f = fetch(a & ~3)
            if f is not None:
                r[rd] = f >> 8 * (a & 3) & 0xFF if n == 1 else f
            else:
                r[rd] = int.from_bytes((yield (a, n)), "little")
        elif op >> 25 == 1:                             # data proc, immediate
            k, s = op >> 21 & 15, op >> 20 & 1
            rn, rd, rot, imm = (op >> 16 & 15, op >> 12 & 15, op >> 7 & 30,
                                op & 0xFF)
            imm = (imm >> rot | imm << 32 - rot) & 0xFFFFFFFF
            if k == 13:
                r[rd] = imm
            elif k == 15:
                r[rd] = ~imm & 0xFFFFFFFF
            elif k == 4:
                r[rd] = r[rn] + imm & 0xFFFFFFFF
            elif k in (2, 10):
                d = r[rn] - imm & 0xFFFFFFFF
                if s:
                    z, c, nflag = d == 0, r[rn] >= imm, d >> 31
                    v = ((r[rn] ^ imm) & (r[rn] ^ d)) >> 31
                if k == 2:
                    r[rd] = d
            else:
                return None
            if s and k not in (2, 10):
                return None
        else:
            return None
        pc = nxt
    return None


_REG = {0: "not registered", 1: "registered", 2: "trying to register", 3: "registration denied", 5: "registered roaming"}
_CONN = {0: "idle", 1: "trying to connect", 2: "connected", 3: "dialing", 4: "ringing", 5: "no carrier", 6: "picked up", 7: "hanging up", 8: "terminated"}
_POWER = {0: "off", 1: "on", 2: "sleep"}
_SIM = {0: "unknown", 1: "missing", 2: "not locked", 3: "locked", 4: "puk locked"}
_SERVICE = {0: "unknown", 1: "active", 2: "inactive", 3: "pending"}
_PKT = {0: "No OTASP", 1: "No DMU", 2: "OTASP Ok"}
_FREQ = {0: "auto", 1: "high (1900)", 2: "low (850)", 3: "hspa", 4: "unknown"}
MODEM_ERRORS = (
    "no signal", "not registered", "cannot connect", "ack timeout",
    "cannot decrypt", "cannot encrypt", "server error", "resetting",
    "SIM locked", "SIM missing", "PDP denied",
    "command aborted", "module down", "2-way failed",
    "Go!Bridge: No Backend Connection", "Go!Bridge: No Ports Available",
    "Go!Bridge: Supervision Failure", "Go!Bridge: No IP Address",
    "Go!Bridge: No Link")


#: x of the value next to each label: 26 + the label's width in font 0x21
#: (0x0030A950 E lays the row out from the font).  Same in both images.
MODEM_VALUE_X = {
    "Signal Strength:": 147, "Serial Number:": 138, "Subscriber ID:": 133,
    "Registration Status:": 176, "Cellular Network:": 157,
    "Connection Status:": 171, "Power Status:": 132, "Sim Status:": 114,
    "Service Status:": 142, "Radio Frequency:": 158, "Error:": 69}


def radio_modem_plan(obj, env):
    """T = driver table pointer; T itself (0x4C bytes, skipped when it is in
    flash); scroll; then one read per getter that looks at RAM (the no-modem
    and the constant drivers need none).  Rows are label/value pairs at
    y = 36 + 20 * row, label x = 22, value x = MODEM_VALUE_X.  The row controls
    are built at run time: a design-time tree has no widget at these origins."""
    img = env.image

    def fetch(a):
        if 0 < a and a + 4 <= min(len(img), 0x00800000):
            return struct.unpack_from("<I", img, a)[0]
        return None

    t, = u32s((yield (env.a("modem_table"), 4)))
    w = [fetch(t + 4 * i) for i in range(19)]
    if None in w:
        if not 0x01000000 <= t < 0x02000000:
            return None
        w = u32s((yield (t, 0x4C)))
    if any(p and not 0x1000 < p < len(img) for i, p in enumerate(w)
           if i in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 18)):
        return None
    first, = u32s((yield (obj + 0xC8, 4)))
    if first >= 0x80000000:
        first = 0
    if first > 40:
        return None

    def get(i):
        return (yield from arm_getter(fetch, w[i]))

    def string(i):
        p = yield from get(i)
        if p is None:
            return None
        if p == 0:                       # SetText(NULL): the value is blank
            return ""
        if p + 4 <= len(img) and p < 0x00800000:
            return ascii_z(img[p:p + 0x40])
        return ascii_z((yield (p, 0x20)))

    def pick(m, v):
        return None if v is None else m.get(v, "unknown")

    rows = []
    if w[8]:
        s = yield from get(8)
        rows.append(("Signal Strength:", None if s is None else "%d/31" % s))
    if w[10]:
        rows.append(("Serial Number:", (yield from string(10))))
    if w[9]:
        rows.append(("Subscriber ID:", (yield from string(9))))
    if w[0]:
        rows.append(("Registration Status:", pick(_REG, (yield from get(0)))))
    if w[18] and w[16] & 8:
        rows.append(("Cellular Network:", (yield from string(18))))
    if w[1]:
        c = pick(_CONN, (yield from get(1)))
        if w[6]:
            p = yield from get(6)
            if p is None or c is None:
                c = None
            elif p != 3:
                c += " (%s)" % _PKT.get(p, "unknown")
        rows.append(("Connection Status:", c))
    if w[2]:
        rows.append(("Power Status:", pick(_POWER, (yield from get(2)))))
    if w[4]:
        rows.append(("Sim Status:", pick(_SIM, (yield from get(4)))))
    if w[5]:
        rows.append(("Service Status:", pick(_SERVICE, (yield from get(5)))))
    if w[3]:
        rows.append(("Radio Frequency:", pick(_FREQ, (yield from get(3)))))
    if w[7]:
        e = yield from get(7)
        if e is None:
            rows.append(("Error:", None))
        else:
            rows += [("Error:", t) for i, t in enumerate(MODEM_ERRORS)
                     if e >> i & 1]
    r = Result({}, 0, len(rows), first)
    for k, (label, value) in enumerate(rows[first:first + 8]):
        r.text[(22, 36 + 20 * k)] = label
        r.text[(MODEM_VALUE_X[label], 36 + 20 * k)] = value
        r.rows = k + 1
    return r


# ----------------------------------------------------------------- Z-Wave
# Every Z-Wave list keeps {count, node number * 232} and three row pointers,
# and shows the up key iff offset > 0 and the down key iff offset < count - 3.
# The row and node numbers are therefore known before any row is read; each row
# costs one read for its members and two for each text that is left.
VISIBLE, FACE = 0x44, 0x130              # any widget: bit 0; button: bitmap id
#: {row class: (origin of the row number, origin of the node number)}
ROW_NUMBERS = {
    "ZWaveDeviceButton": ((339, 4), (339, 21)),
    "ZWaveBasicDeviceButton": ((343, 3), (295, 3)),
    "ZWaveRemoveDeviceControl": ((339, 4), (308, 4)),
    "AssociationControl": ((302, 4), (302, 21)),
    "AddDeviceControl": ((343, 3), (295, 3)),
    "RemoveDeviceControl": ((342, 4), None),
    "DeviceDiscoveredControl": ((342, 4), None),
}
#: Row classes whose plate (member +0x9C) has another colour for a device that
#: failed inclusion or whose information is not complete.
PLATE_ROWS = {"E": ("ZWaveDeviceButton", "ZWaveBasicDeviceButton"),
              "G": ("ZWaveBasicDeviceButton",)}
BACK_ROWS = ("AddDeviceControl",)        # the colour is the row's background
#: Row classes that say the same whatever the device is.
STATIC_ROWS = {"E": ("RemoveDeviceControl",),
               "G": ("RemoveDeviceControl", "DeviceDiscoveredControl")}
CAPTIONS = ((212, 21), (251, 21))        # the word `node:`, from the constructor


def _own(env, count=None, offset=None):
    r = Result({}, count=count, offset=offset)
    r.own = True
    env.partial = r
    return r


def _nodes(b, count, offset, at):
    """Node numbers of the rows shown: from `b`, which starts at the count
    word, else read at `at` (the address of that word)."""
    n = min(3, count - offset)
    lo = 4 + 4 * offset
    if n <= 0:
        return []
    if lo + 4 * n > len(b):
        b, lo = (yield (at + lo, 0x20)), 0
    return list(u32s(b[lo:lo + 4 * n]))


def _zw_rows(r, env, ptrs, classes, nodes, x=13, y0=55, pitch=48):
    """Fill in `r` with the rows at `ptrs`.  False: not the layout we know."""
    if any(p and not _heap(p) for p in ptrs):
        return False
    n = next((k for k, p in enumerate(ptrs) if not p), 3)
    r.look = [{"control": c} for c in classes[:n]]
    r.rows = n
    for k in range(n):
        slots = control_slots(classes[k], env.tag)
        row, node = ROW_NUMBERS[classes[k]]
        for _m, (dx, dy), _k in slots:
            if classes[k] not in STATIC_ROWS[env.tag] and (
                    dx, dy) not in CAPTIONS:
                r.text[(x + dx, y0 + pitch * k + dy)] = None
        r.text[(x + row[0], y0 + pitch * k + row[1])] = str(r.offset + k + 1)
        if node and k < len(nodes) and 0 < nodes[k] <= 0xFF:
            r.text[(x + node[0], y0 + pitch * k + node[1])] = str(nodes[k])
    plates = []
    for k in range(n):
        cls, look = classes[k], r.look[k]
        if cls in STATIC_ROWS[env.tag]:
            continue                       # nothing in it left to read
        b = yield (ptrs[k] + 0x8C, 0x38)
        w = u32s(b)
        if cls in BACK_ROWS and w[0] & 0xFFFF:
            look["back"] = w[0] & 0xFFFF
        if cls == "AssociationControl":
            _association_look(look, w[(0xBC - 0x8C) // 4], b[0xC0 - 0x8C])
        if cls in PLATE_ROWS[env.tag]:
            plates.append((look, w[(0x9C - 0x8C) // 4]))
        todo = []
        for m, (dx, dy), kind in control_slots(cls, env.tag):
            o, p = (x + dx, y0 + pitch * k + dy), w[(m - 0x8C) // 4]
            if r.text.get(o, "") is None and _heap(p):
                todo.append((o, p, kind))
        # a row's strings were made one after the other: fetch neighbours in one
        # read (`_widget_text` then finds them there)
        at = []
        for _o, p, _k in todo:
            t = u32s((yield (p + 0x50, 0x10)))[2]
            if 0x01000000 <= t < 0x02000000:
                at.append(t)
        for a, b in zip(sorted(at), sorted(at)[1:]):
            if b - a <= 0xA0:
                yield (a, b - a + 0x40)
        for o, p, kind in todo:
            r.text[o] = yield from _widget_text(p, kind, env.vtables)
    for look, p in plates:                 # last: the texts matter more
        if _heap(p):
            look["plate"] = u32s((yield (p + FACE, 0x20)))[0] & 0xFFFF
    return True


def _association_look(look, mode, ticked):
    if mode == 0:                          # the device list: no tick box
        look.update(hide=((336, 4),), widen={(8, 20): 40},
                    move={(212, 21): 40, (302, 21): 40, (302, 4): 40})
    elif mode in (1, 3):
        look["icon"] = 0x62 if ticked else 0x61


def zw_user_devices_plan(obj, env):
    off, _f, title, line2 = u32s((yield (env.a("zw_user"), 0x20)))[:4]
    b = yield (obj + 0xA4, 0x30)
    w = u32s(b)
    r = _own(env, w[3], scroll(off, w[3]))
    r.text[(12, 4)], r.text[(12, 24)] = env.string(title), env.string(line2)
    nodes = yield from _nodes(b[12:], w[3], r.offset, obj + 0xB0)
    ok = yield from _zw_rows(r, env, w[:3], ["ZWaveDeviceButton"] * 3, nodes)
    return r if ok else None


def zw_children_plan(obj, env):
    """A device's endpoints; the panel prints `channel` and endpoint + 1."""
    w = u32s((yield (obj + 0xA8, 0x20)))
    off = scroll(w[4], w[3])
    r = _own(env, w[3], off)
    ok = yield from _zw_rows(r, env, w[:3], ["ZWaveDeviceButton"] * 3,
                             [off + k + 1 for k in range(3)])
    if not ok:
        return None
    for k in range(r.rows):
        r.text[(13 + 251, 55 + 48 * k + 21)] = env.string(0x12C)
    yield from _titles(r, "ZWaveUserDevicesChildrenScreen", obj, env)
    return r


def _titles(r, name, obj, env):
    t = yield from slot_plan(name, obj, env, env.vtables)
    r.text.update(t.text)


def zw_controllers_plan(obj, env):
    off = u32s((yield (env.a("zw_ctl_scroll"), 0x20)))[0]
    b = yield (obj + 0xA4, 0x30)
    w = u32s(b)
    r = _own(env, w[3], scroll(off, w[3]))
    nodes = yield from _nodes(b[12:], w[3], r.offset, obj + 0xB0)
    ok = yield from _zw_rows(r, env, w[:3], ["AddDeviceControl"] * 3, nodes)
    return r if ok else None


def zw_devices_plan(obj, env):
    off = u32s((yield (env.a("zw_dev_scroll"), 0x20)))[0]
    b = yield (env.a("zw_devices"), 0x20)
    n = u32s(b)[0]
    r = _own(env, n, scroll(off, n))
    ptrs = u32s((yield (obj + 0xA4, 0x20)))[:3]
    nodes = yield from _nodes(b, n, r.offset, env.a("zw_devices"))
    ok = yield from _zw_rows(r, env, ptrs, ["ZWaveBasicDeviceButton"] * 3,
                             nodes)
    return r if ok else None


def zw_remove_failed_plan(obj, env):
    b = yield (obj + 0xA4, 0x20)
    off, n = u32s(b)[:2]
    r = _own(env, n, scroll(off, n))
    ptrs = u32s((yield (obj + 0x44C, 0x20)))[:3]
    nodes = yield from _nodes(b[4:], n, r.offset, obj + 0xA8)
    ok = yield from _zw_rows(r, env, ptrs, ["ZWaveRemoveDeviceControl"] * 3,
                             nodes)
    return r if ok else None


def associations_plan(obj, env):
    state, off = u32s((yield (env.a("zw_assoc"), 0x20)))[:2]
    b = yield (obj + 0xB4, 0x30)
    w = u32s(b)
    r = _own(env, w[3], scroll(off, w[3]))
    sel = u32s((yield (obj + 0x46C, 0x20)))
    if state in (0, 1, 3):
        picked = sel[0] != sel[1]          # a vector: begin, end
        r.shown = {0xA4: state == 3, 0xAC: state == 3,
                   0xA8: state == 3 and picked, 0xB0: state == 1 and picked}
    nodes = yield from _nodes(b[12:], w[3], r.offset, obj + 0xC0)
    ok = yield from _zw_rows(r, env, w[:3], ["AssociationControl"] * 3, nodes)
    if not ok:
        return None
    yield from _titles(r, "AssociationsScreen", obj, env)
    return r


def add_remove_plan(obj, env):
    e = env.tag == "E"
    mode = u32s((yield (env.a("zw_mode"), 0x20)))[0]
    if mode not in (5, 6):
        return None
    count, rows = (0xCC, 0x470) if e else (0xC4, 0x468)
    lo = 0xA4 if e else count
    b = yield (obj + lo, 0x38 if e else 0x20)
    c = yield (obj + rows, 0x20)
    n, off = u32s(b[count - lo:])[0], u32s(c)[3]
    r = _own(env, n, scroll(off, n))
    if mode == 5:
        ids = (0x6F2, 0x6F3) if e else (0x6A8, 0x6A9)
        known = c[16 + r.offset:19 + r.offset]
        if len(known) < 3:
            known = (yield (obj + rows + 0x10 + r.offset, 0x20))[:3]
        cls = ["AddDeviceControl" if f else "DeviceDiscoveredControl"
               for f in known]
    else:
        ids = (0x77E, 0x6F3) if e else (0x704, 0x6A9)
        cls = ["RemoveDeviceControl"] * 3
    r.text[(12, 4)], r.text[(12, 24)] = map(env.string, ids)
    if e:                                  # `back` and `Remove Failed Devices`
        yield from _shown(r, {m: u32s(b)[(m - lo) // 4] for m in (0xA4, 0xC8)})
    nodes = yield from _nodes(b[count - lo:], n, r.offset, obj + count)
    ok = yield from _zw_rows(r, env, u32s(c)[:3], cls, nodes)
    return r if ok else None


def _shown(r, widgets):
    """{member: pointer} -> r.shown"""
    for m, p in widgets.items():
        if _heap(p):
            r.shown[m] = bool((yield (p + VISIBLE, 0x20))[0] & 1)


def zw_home_plan(obj, env):
    """The tiles of features without a device are grey and do nothing (E);
    `check network` turns amber while the panel has failed devices."""
    r = _own(env)
    b = yield (obj + 0x9C, 0x28)
    if env.tag == "E":
        for m, on in zip((0xA0, 0xA4, 0xAC, 0xA8, 0x9C, 0xB4), b[0x20:0x26]):
            if on > 1:
                return None
            if not on:
                r.faces[m] = 0x148
                r.dead.add(m)
    p = u32s(b)[(0xB4 - 0x9C) // 4]
    if _heap(p) and 0xB4 not in r.dead:
        r.faces[0xB4] = u32s((yield (p + FACE, 0x20)))[0] & 0xFFFF
    return r


def zw_basic_device_plan(obj, env):
    r = _own(env)
    w = u32s((yield (obj + 0x9C, 0x20)))
    yield from _shown(r, {0x9C: w[0], 0xA0: w[1]})
    if r.shown.get(0xA0) is not False and _heap(w[2]):
        r.text[(173, 116)] = yield from _widget_text(w[2], "Prompt",
                                                     env.vtables)
    return r


def zw_advanced_plan(obj, env):
    r = _own(env)
    if env.tag == "E":
        w = u32s((yield (obj + 0x9C, 0x20)))
        yield from _shown(r, {0x9C: w[0], 0xA0: w[1]})
        return r
    # 1.19.4 builds `shift controller` only for a network it may hand over
    # (0x5226C); grey in states 4..6.  (Development builds, told by a version
    # name ending in _DEV, always have it.)
    role = u32s((yield (0x0101DE9C, 0x20)))[2]
    flags = yield (0x0101DE9C + 0xF0, 0x20)
    r.shown["shift"] = role == 1 or bool(flags[2] & 2)
    if role in (4, 5, 6):
        r.dead.add("shift")
    return r


def services_plan(obj, env):
    """The alert key beside `Z-Wave` counts failed Z-Wave devices, not the
    panel's own alerts."""
    r = _own(env)
    w = u32s((yield (obj + 0x9C, 0x20)))
    yield from _shown(r, {0xA0: w[1], 0xAC: w[4]})
    if r.shown.get(0xA0) and _heap(w[3]):
        r.text[(369, 61)] = yield from _widget_text(w[3], "Prompt",
                                                    env.vtables)
    if env.tag == "E" and _heap(w[0]):
        r.faces[0x9C] = u32s((yield (w[0] + FACE, 0x20)))[0] & 0xFFFF
    return r


#: {screen class: plan(obj, env)} - use these first.
PLANS = {
    "CodeScreen": code_plan,
    "ArmingScreen": arming_plan,
    "RadioModemInfoScreen": radio_modem_plan,
    "SensorsTestScreen": sensors_test_plan,
    "UsersScreen": users_plan,
    "UserScreen": user_plan,
    "NewCodeKeypadScreen": new_code_plan,
    "ReadyToArmScreen": ready_to_arm_plan,
    "BypassScreen": bypass_plan,
    "BypassedScreen": bypassed_plan,
    "StatusBypassScreen": status_bypass_plan,
    "SystemHistoryScreen": history_plan,
    "AlertsScreen": alerts_plan,
    "AlarmsScreen": alarms_plan,
    "MsgsScreen": msgs_plan,
    "PanelTestsScreen": panel_tests_plan,
    "MessageScreen": static_plan(("msg_title", (20, 10), 0xC8),
                                 ("msg_body", (20, 68), 0x320)),
    "AlarmReportScreen": static_plan(("report_title", (20, 10), 0xC8),
                                     ("report_body", (20, 68), 0x320)),
    "NumericKeypadScreen": static_plan(("numkey_title", (12, 4), 0xC8)),
    "AlphaKeypadScreen": alpha_plan,
    "ZWaveHomeScreen": zw_home_plan,
    "ZWaveAdvancedToolboxScreen": zw_advanced_plan,
    "ZWaveBasicDeviceScreen": zw_basic_device_plan,
    "ZWaveUserDevicesScreen": zw_user_devices_plan,
    "ZWaveUserDevicesChildrenScreen": zw_children_plan,
    "ZWaveControllersScreen": zw_controllers_plan,
    "ZWaveDevicesScreen": zw_devices_plan,
    "ZWaveRemoveFailedDevicesScreen": zw_remove_failed_plan,
    "AssociationsScreen": associations_plan,
    "AddRemoveDevicesScreen": add_remove_plan,
    "ServicesScreen": services_plan,
}


#: The ones that read everything their screen shows (Result.own).
OWN_PLANS = frozenset(n for n in PLANS if n.startswith("ZWave") or n in (
    "AssociationsScreen", "AddRemoveDevicesScreen", "ServicesScreen"))


# ---------------------------------------------- a screen's own widgets, live
class ObjectState:
    """What `object_walk` found.  Whatever is missing was not read (yet).

    text   {(x, y): str}
    shown  {(kind, x, y, n): bool}   n: 0 = first widget of that kind there
    face   {(kind, x, y, n): value}  icon: bitmap number; check box: checked;
                                     slider: which of its dots is lit, 1..12
    rows   None or [{(dx, dy): str or bitmap number}], offset = first row"""

    def __init__(self):
        self.text, self.shown, self.face = {}, {}, {}
        self.rows = self.offset = None

    def keep(self, old):
        """Let what a re-read of the same screen has not reached yet stand as
        it was, so that the picture does not blink."""
        self.text = {**old.text, **self.text}
        self.shown = {**old.shown, **self.shown}
        self.face = {**old.face, **self.face}
        if self.rows is None:
            self.rows, self.offset = old.rows, old.offset
        elif old.rows and self.offset in (None, old.offset):
            self.offset = old.offset
            self.rows = [{**(old.rows[k] if k < len(old.rows) else {}), **r}
                         for k, r in enumerate(self.rows)]


def _widget_state(st, p, key, vtables):
    h = u32s((yield (p + 0x40, 0x18)))     # style, status, id, -, vtable, icon
    if h[4] != vtables.get(_KIND[key[0]]):
        return
    st.shown[key] = bool(h[1] & 1)
    if key[0] == "I":
        st.face[key] = h[5]
    elif key[0] == "C":
        st.face[key] = bool(h[0] & 0x20000)
    elif key[0] == "S":
        st.face[key] = u32s((yield (p + 0xD4, 4)))[0]


def _slot_text(st, p, path, origin, kind, vtables):
    for off in path[1:]:
        p = u32s((yield (p + off, 4)))[0]
        if not _heap(p):
            return
    if _heap(p):
        if not u32s((yield (p + 0x40, 0x18)))[1] & 1:
            st.text[origin] = ""           # hidden, whatever it still says
            return
        t = yield from _widget_text(p, kind, vtables)
        if t is not None:
            st.text[origin] = t


def _row_cell(cell, d, p, kind, vtables):
    if kind == "Icon":
        h = u32s((yield (p + 0x50, 8)))
        t = h[1] if h[0] == vtables["PegIcon"] else None
    else:
        t = yield from _widget_text(p, kind, vtables)
    if t is not None:
        cell[d] = t


def object_walk(name, obj, tag, vtables, raw, again=False):
    """(ObjectState, finished) of a WATCH screen.  First its buttons are read,
    then its texts; `again`, after a press, the other way round."""
    st = ObjectState()
    watch = watch_for(name, tag)
    slots = () if name in PLANS else slots_for(name, tag)   # its plan's job
    array = ROW_ARRAYS.get(name)
    offs = {w[0] for w in watch} | {s[0][0] for s in slots}
    if array:
        offs |= {array[0], array[0] + 4, array[0] + 8}
    if not offs:
        return st, True
    spans = _spans(sorted(offs))
    got = _fetch(tuple((obj + lo, hi - lo) for lo, hi in spans), raw)
    if got is None:
        return st, False
    member = {lo + 4 * i: v for (lo, _hi), b in zip(spans, got)
              for i, v in enumerate(u32s(b))}
    buttons, marks, texts, count = [], [], [], {}
    for off, k, x, y in watch:
        n = count[k, x, y] = count.get((k, x, y), -1) + 1
        if _heap(member[off]):
            (buttons if k == "B" else marks).append(
                _widget_state(st, member[off], (k, x, y, n), vtables))
    for path, origin, kind in slots:
        if _heap(member[path[0]]):
            texts.append(_slot_text(st, member[path[0]], path, origin, kind,
                                    vtables))
    first, last = (marks + texts, buttons) if again else (
        buttons + marks + texts, [])
    done = side_by_side(first, raw)
    done = _rows(st, array, member, tag, vtables, raw) and done
    return st, side_by_side(last, raw) and done


def _rows(st, array, member, tag, vtables, raw):
    """Read the rows of the list `array`, if there is one.  True when done."""
    if not array:
        return True
    ptrs = [member[array[0] + 4 * k] for k in range(3)]
    ptrs = ptrs[:ptrs.index(0)] if 0 in ptrs else ptrs
    if not all(map(_heap, ptrs)):
        return True
    cs = control_slots(array[1], tag)
    st.rows = [{} for _p in ptrs]
    lo, hi = min(c[0] for c in cs), max(c[0] for c in cs) + 4
    got = ptrs and _fetch(tuple((p + lo, hi - lo) for p in ptrs), raw)
    if got is None:
        return False
    cells = []
    for k, b in enumerate(got):
        for o, d, kind in cs:
            q = u32s(b)[(o - lo) // 4]
            if _heap(q) and (k == 0 or d not in ROW_NUMBER):
                cells.append(_row_cell(st.rows[k], d, q, kind, vtables))
    done = side_by_side(cells, raw)
    # the rows are numbered one after another: only the first number is read
    for d in ROW_NUMBER & set(st.rows[0] if st.rows else ()):
        if st.rows[0][d].isdigit():
            st.offset = int(st.rows[0][d]) - 1
            for k in range(1, len(st.rows)):
                st.rows[k][d] = str(st.offset + k + 1)
    return done


#: Where the row controls of the WATCH screens keep the row's number.
ROW_NUMBER = {(339, 4), (190, 4)}


# -------------------------------------------------- the general fall-backs
def slots_for(name, tag):
    """((member path, origin, kind), ...) of `name`'s run-time text widgets."""
    d = SLOTS_E if tag == "E" else SLOTS_G
    return d.get(name) or SLOTS.get(name, ())


def watch_for(name, tag):
    return tag == "E" and WATCH_E.get(name) or WATCH[name]


def control_slots(name, tag):
    s = CONTROL_SLOTS.get(name, ())
    return s[tag] if isinstance(s, dict) else s


def _heap(p):
    return 0x01600000 <= p < 0x02000000 and not p & 3


def _widget_text(p, kind, vtables):
    """1 read for the header words +0x50..+0x5F, then the text."""
    h = u32s((yield (p + 0x50, 0x10)))
    if h[0] != vtables["Peg" + kind]:
        return None
    if h[2] == 0:
        return ""
    if not 0x01000000 <= h[2] < 0x02000000:
        return None
    for n in (0x40, 0x80, 0xC0, 0x320):
        t = wide((yield (h[2], n)))
        if t is not None:
            return t
    return None


def slot_plan(name, obj, env, vtables, only=None):
    """Read `name`'s text widgets through the pointers its object keeps:
    1 read for a run of members + (title: 1) + 2 per widget.  `vtables` maps
    PegPrompt/PegTextBox/PegEditField to this image's vtable words.  `only` =
    origins still wanted."""
    r = Result({})
    todo = [s for s in slots_for(name, env.tag)
            if only is None or s[1] in only]
    members = {}
    for lo, hi in _spans(sorted({p[0] for p, _, _ in todo})):
        for i, v in enumerate(u32s((yield (obj + lo, hi - lo)))):
            members[lo + 4 * i] = v
    inner = {}
    for path, origin, kind in todo:
        p = members[path[0]]
        r.text[origin] = None
        if not _heap(p):
            continue
        if len(path) == 2:
            if p not in inner:
                inner[p] = u32s((yield (p + 0x9C, 8)))
            p = inner[p][(path[1] - 0x9C) // 4]
            if not _heap(p):
                continue
        r.text[origin] = yield from _widget_text(p, kind, vtables)
    return r


def _spans(offs):
    out = []
    for o in offs:
        if out and o + 4 - out[-1][0] <= 0x40:
            out[-1][1] = o + 4
        else:
            out.append([o, o + 4])
    return out


def row_slot_plan(name, obj, env, vtables, only=None):
    """The rows actually drawn: 1 read for the row pointers, 1 per row, 2 per
    text.  `only` = control member offsets wanted (skip the row number)."""
    off, control, x, y0, pitch = ROW_ARRAYS[name]
    ptrs = u32s((yield (obj + off, 0xC)))
    r = Result({}, 0)
    cs = control_slots(control, env.tag)
    lo, hi = min(c[0] for c in cs), max(c[0] for c in cs) + 4
    for k, p in enumerate(ptrs):
        if p == 0:
            break
        if not _heap(p):
            return None
        m = u32s((yield (p + lo, hi - lo)))
        r.rows += 1
        for o, (dx, dy), kind in cs:
            if only is not None and o not in only:
                continue
            q = m[(o - lo) // 4]
            r.text[(x + dx, y0 + pitch * k + dy)] = (
                (yield from _widget_text(q, kind, vtables)) if _heap(q)
                else None)
    return r
