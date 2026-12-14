from __future__ import annotations

LOCAL_EXECUTORS = {
    'assert_visual': 'vlm', 'persona_subtask': 'ai_persona',
    'human_input_text': 'hitl',
    'confirm_login_state': 'internal',
    'note': 'internal',
    'sample': 'internal',
}


CATALOG_CHILDREN = {
    'input_text': ('tap_element',),
    'confirm_login_state': (),
    'get_otp': ('plugin.gmail.fetch_otp',),
    'fsm_navigate': ('tap_element', 'press_key'),
    'operation.check_box': ('tap_element',),
    'accept_legal_consent': ('tap_element', 'press_key'), 'dismiss_ime': ('press_key',),
    'request_sms_code': ('tap_element', 'press_key'),
    'wait_screen_ready': ('probe_device_state', 'get_foreground_app'),
}

FRAMEWORK_CHILDREN = {
    'confirm_login_state': ('read_web_auth', 'hierarchy', 'screenshot'),
    'operation.check_box': ('hierarchy', 'screenshot'),
}

CHILDREN = {
    parent: tuple(dict.fromkeys((*CATALOG_CHILDREN.get(parent, ()), *children)))
    for parent, children in FRAMEWORK_CHILDREN.items()
}
for _parent, _children in CATALOG_CHILDREN.items():
    CHILDREN[_parent] = tuple(dict.fromkeys((*_children, *FRAMEWORK_CHILDREN.get(_parent, ()))))
