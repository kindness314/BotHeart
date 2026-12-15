import asyncio
import json
from datetime import datetime

from botheart.douyin_streak import (
    SHANGHAI_TZ,
    DouyinStreakService,
    MultiDouyinStreakService,
    StreakTargetConfig,
    evaluate_streak_data,
    load_multi_streak_config,
    load_streak_state,
)

# Synthetic Douyin server-authoritative schedule shape
_SAMPLE_CHAT_DATA = json.dumps({
    'expire_time': 1797004800,
    'flame_infos': [
        {'days': 414, 'start': 1796831825, 'end': 1796832000, 'level': 'normal|normal', 'state': 1},
        {'days': 414, 'start': 1796832000, 'end': 1796918400, 'level': 'gray|normal', 'state': 2},
        {'days': 414, 'start': 1796918400, 'end': 1797004800, 'level': 'to_recover|normal', 'state': 3},
    ],
    'update_time_ms': 1796831835991,
})

_RENEWED_CHAT_DATA = json.dumps({
    'expire_time': 1797091200,
    'flame_infos': [
        {'days': 415, 'start': 1796832000, 'end': 1796918400, 'level': 'normal|normal', 'state': 1},
    ],
    'update_time_ms': 1796864400000,
})

_TS_DEC09 = datetime(2026, 12, 9, 23, 58, 0, tzinfo=SHANGHAI_TZ).timestamp()
_TS_DEC10 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=SHANGHAI_TZ).timestamp()
_TS_DEC11 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=SHANGHAI_TZ).timestamp()

_OWNER_UID = '10000001'
_PEER_1_UID = '20000001'
_PEER_2_UID = '20000002'
_PEER_3_UID = '20000003'
_CONV_1 = f'0:1:{_PEER_1_UID}:{_OWNER_UID}'
_CONV_2 = f'0:1:{_PEER_2_UID}:{_OWNER_UID}'
_CONV_3 = f'0:1:{_PEER_3_UID}:{_OWNER_UID}'


def test_evaluate_streak_data_distinguishes_renewed_due_and_broken():
    assert evaluate_streak_data(_SAMPLE_CHAT_DATA, now=_TS_DEC09)['status'] == 'already_renewed'
    due = evaluate_streak_data(_SAMPLE_CHAT_DATA, now=_TS_DEC10)
    assert due['status'] == 'due' and due['days'] == 414
    assert evaluate_streak_data(_SAMPLE_CHAT_DATA, now=_TS_DEC11)['status'] == 'broken_to_recover'
    assert evaluate_streak_data('', now=_TS_DEC10)['status'] == 'unknown'
    assert evaluate_streak_data('not-json', now=_TS_DEC10)['status'] == 'unknown'


class FakeStreakCDP:
    def __init__(self, *, flip_streak=True, bump_sort=True):
        self.targets = [{
            'type': 'page',
            'url': 'https://www.douyin.com/chat?isPopup=1',
            'webSocketDebuggerUrl': 'ws://127.0.0.1:9224/cdp/page/1',
        }]
        self.probe = {
            'pageState': 'authenticated',
            'headerCount': 1,
            'headerTitle': '示例好友A',
            'convId': _CONV_1,
            'ownerUid': _OWNER_UID,
            'peerSecUid': 'sec_peer_a',
            'sortOrder': '501796832175142',
            'consecutiveChatData': _SAMPLE_CHAT_DATA,
            'editor': {'isEmpty': True, 'obscured': False, 'x': 376, 'y': 569},
        }
        self.flip_streak = flip_streak
        self.bump_sort = bump_sort
        self.sends: list[str] = []

    async def list_targets(self):
        return list(self.targets)

    async def evaluate(self, target, expression: str):
        if 'consecutiveChatData' in expression:
            return dict(self.probe)
        return {'found': False}

    async def click_point(self, target, x: float, y: float):
        pass

    async def click_and_send_text(
        self, target, x: float, y: float, text: str, *, expected_conv_id: str = '', expected_date: str = ''
    ):
        self.sends.append(text)
        if self.bump_sort:
            self.probe['sortOrder'] = '501796864400000'
        if self.flip_streak:
            self.probe['consecutiveChatData'] = _RENEWED_CHAT_DATA


def _make_cfg(tmp_path, *, enabled=True) -> StreakTargetConfig:
    return StreakTargetConfig(
        conv_id=_CONV_1,
        owner_uid=_OWNER_UID,
        peer_sec_uid='sec_peer_a',
        display_title='示例好友A',
        state_file=tmp_path / 'streak_state.json',
        auto_send_enabled=enabled,
        verify_timeout_s=0.05,
        verify_interval_s=0.01,
    )


async def test_renew_once_persists_before_send_and_blocks_same_day_duplicates_and_concurrency(tmp_path):
    cdp = FakeStreakCDP(flip_streak=True)
    cfg = _make_cfg(tmp_path, enabled=True)
    svc = DouyinStreakService(cdp, cfg, wall=lambda: _TS_DEC10)

    r1, r2 = await asyncio.gather(svc.renew_once(), svc.renew_once())
    assert cdp.sends == ['1']
    assert r1['status'] == 'renewed_confirmed'
    assert r1['message_confirmed'] is True
    assert r1['streak_confirmed'] is True
    assert r1['days'] == 415
    assert r2['status'] == 'renewed_confirmed'

    cdp.probe['consecutiveChatData'] = _SAMPLE_CHAT_DATA
    restarted = DouyinStreakService(cdp, cfg, wall=lambda: _TS_DEC10 + 3600)
    r3 = await restarted.renew_once()
    assert cdp.sends == ['1']
    assert r3['status'] == 'renewed_confirmed'
    assert load_streak_state(cfg.state_file)['date'] == '2026-12-10'


async def test_renew_once_refuses_draft_obscured_wrong_target_disabled_and_broken_streak(tmp_path):
    cdp = FakeStreakCDP()
    svc_off = DouyinStreakService(cdp, _make_cfg(tmp_path, enabled=False), wall=lambda: _TS_DEC10)
    assert (await svc_off.renew_once(manual=False))['status'] == 'disabled'
    assert cdp.sends == []

    svc = DouyinStreakService(cdp, _make_cfg(tmp_path, enabled=True), wall=lambda: _TS_DEC10)
    cdp.probe['editor'] = {'isEmpty': False, 'obscured': False, 'x': 376, 'y': 569}
    assert (await svc.renew_once())['status'] == 'draft_not_empty'
    assert cdp.sends == []

    cdp.probe['editor'] = {'isEmpty': True, 'obscured': True, 'x': 376, 'y': 569}
    assert (await svc.renew_once())['status'] == 'editor_obscured'
    assert cdp.sends == []
    cdp.probe['editor'] = {'isEmpty': True, 'obscured': False, 'x': 376, 'y': 569}

    strict_cfg = StreakTargetConfig(
        conv_id=_CONV_1,
        owner_uid=_OWNER_UID,
        owner_sec_uid='expected_sec_me',
        peer_sec_uid='sec_peer_a',
        display_title='示例好友A',
        state_file=tmp_path / 'strict.json',
        auto_send_enabled=True,
    )
    svc_strict = DouyinStreakService(cdp, strict_cfg, wall=lambda: _TS_DEC10)
    cdp.probe['ownerSecUid'] = ''
    assert (await svc_strict.renew_once())['status'] == 'unavailable'
    cdp.probe['ownerSecUid'] = 'peer_impersonator_sec'
    assert (await svc_strict.renew_once())['status'] == 'account_mismatch'
    assert cdp.sends == []

    cdp.probe['convId'] = f'0:1:99999:{_OWNER_UID}'
    assert (await svc.renew_once())['status'] == 'target_mismatch'
    assert cdp.sends == []
    cdp.probe['convId'] = _CONV_1

    svc_next = DouyinStreakService(cdp, _make_cfg(tmp_path, enabled=True), wall=lambda: _TS_DEC11)
    assert (await svc_next.renew_once())['status'] == 'broken_to_recover'
    assert cdp.sends == []


async def test_sent_without_streak_flip_records_sent_confirmed_and_never_resends(tmp_path):
    cdp = FakeStreakCDP(flip_streak=False, bump_sort=True)
    svc = DouyinStreakService(cdp, _make_cfg(tmp_path, enabled=True), wall=lambda: _TS_DEC10)
    res = await svc.renew_once()
    assert res['status'] == 'sent_confirmed'
    assert res['message_confirmed'] is True
    assert res['streak_confirmed'] is False
    assert cdp.sends == ['1']
    res2 = await svc.renew_once()
    assert res2['status'] == 'sent_confirmed'
    assert cdp.sends == ['1']


class FakeMultiStreakCDP:
    def __init__(self, convs: dict[str, dict]):
        self.targets = [{
            'type': 'page',
            'url': 'https://www.douyin.com/chat?isPopup=1',
            'webSocketDebuggerUrl': 'ws://127.0.0.1:9224/cdp/page/1',
        }]
        self.convs = convs
        self.selected = next(iter(convs))
        self.clicks: list[str] = []
        self.sends: list[tuple[str, str]] = []

    async def list_targets(self):
        return list(self.targets)

    async def evaluate(self, target, expression: str):
        if 'Read-only scan of left conversation list' in expression:
            return {
                'pageState': 'authenticated',
                'items': {
                    cid: {'convId': cid, 'peerSecUid': info['peerSecUid'], 'consecutiveChatData': info['consecutiveChatData']}
                    for cid, info in self.convs.items()
                },
            }
        if 'scrollIntoView' in expression:
            for cid in self.convs:
                if f'"{cid}"' in expression:
                    self._pending_click = cid
                    return {'found': True, 'x': 120, 'y': 240}
            return {'found': False}
        cur = self.convs[self.selected]
        return {
            'pageState': 'authenticated',
            'headerCount': 1,
            'headerTitle': cur['title'],
            'convId': self.selected,
            'ownerUid': cur['creatorUid'],
            'ownerSecUid': 'owner_sec_me',
            'peerSecUid': cur['peerSecUid'],
            'sortOrder': cur['sortOrder'],
            'consecutiveChatData': cur['consecutiveChatData'],
            'editor': {'isEmpty': cur['editorEmpty'], 'obscured': False, 'x': 376, 'y': 569},
        }

    async def click_point(self, target, x: float, y: float):
        self.selected = self._pending_click
        self.clicks.append(self.selected)

    async def click_and_send_text(
        self, target, x: float, y: float, text: str, *, expected_conv_id: str = '', expected_date: str = ''
    ):
        self.sends.append((self.selected, text))
        cur = self.convs[self.selected]
        cur['sortOrder'] = str(int(cur['sortOrder']) + 100)
        cur['consecutiveChatData'] = _RENEWED_CHAT_DATA


async def test_multi_target_respects_not_before_date_and_handles_mixed_states(tmp_path):
    due_dec11 = json.dumps({
        'flame_infos': [{'days': 286, 'start': 1796918400, 'end': 1797004800, 'level': 'gray|normal', 'state': 2}],
        'update_time_ms': 1796831835991,
    })
    lit_dec11 = json.dumps({
        'flame_infos': [{'days': 415, 'start': 1796918400, 'end': 1797004800, 'level': 'normal|normal', 'state': 1}],
        'update_time_ms': 1796920000000,
    })
    convs = {
        _CONV_1: {
            'title': '示例好友A', 'creatorUid': _OWNER_UID,
            'peerSecUid': 'peer_1', 'sortOrder': '100', 'consecutiveChatData': lit_dec11, 'editorEmpty': True,
        },
        _CONV_2: {
            'title': '示例好友B', 'creatorUid': _PEER_2_UID,
            'peerSecUid': 'peer_2', 'sortOrder': '200', 'consecutiveChatData': due_dec11, 'editorEmpty': True,
        },
        _CONV_3: {
            'title': '示例好友C', 'creatorUid': _OWNER_UID,
            'peerSecUid': 'peer_3', 'sortOrder': '300', 'consecutiveChatData': due_dec11, 'editorEmpty': False,
        },
    }
    cfg_file = tmp_path / 'targets.json'
    cfg_file.write_text(json.dumps({
        'owner_uid': _OWNER_UID,
        'owner_sec_uid': 'owner_sec_me',
        'auto_send_enabled': True,
        'not_before_date': '2026-12-11',
        'targets': [
            {'conv_id': _CONV_1, 'peer_sec_uid': 'peer_1', 'display_title': '示例好友A'},
            {'conv_id': _CONV_2, 'peer_sec_uid': 'peer_2', 'display_title': '示例好友B'},
            {'conv_id': _CONV_3, 'peer_sec_uid': 'peer_3', 'display_title': '示例好友C'},
        ],
    }, ensure_ascii=False), encoding='utf-8')

    state_file = tmp_path / 'multi_state.json'
    targets, auto_send, not_before = load_multi_streak_config(cfg_file, state_file)
    targets = [
        StreakTargetConfig(
            conv_id=t.conv_id, owner_uid=t.owner_uid, owner_sec_uid=t.owner_sec_uid,
            peer_sec_uid=t.peer_sec_uid, display_title=t.display_title, state_file=state_file,
            auto_send_enabled=True, not_before_date=not_before, verify_timeout_s=0.05, verify_interval_s=0.01,
        )
        for t in targets
    ]
    cdp = FakeMultiStreakCDP(convs)

    svc_today = MultiDouyinStreakService(
        cdp, targets, state_file=state_file, auto_send_enabled=auto_send,
        not_before_date=not_before, between_targets_s=0, wall=lambda: _TS_DEC10,
    )
    res_today = await svc_today.renew_once(manual=True)
    assert res_today['status'] == 'scheduled_future'
    assert cdp.clicks == []
    assert cdp.sends == []

    svc_tomorrow = MultiDouyinStreakService(
        cdp, targets, state_file=state_file, auto_send_enabled=auto_send,
        not_before_date=not_before, between_targets_s=0, wall=lambda: _TS_DEC11,
    )
    res_tmr = await svc_tomorrow.renew_once()
    assert cdp.sends == [(_CONV_2, '1')]
    assert _CONV_1 not in cdp.clicks
    assert '有草稿' in res_tmr['message']

    await svc_tomorrow.renew_once()
    assert cdp.sends == [(_CONV_2, '1')]


async def test_multi_target_recovers_missing_owner_sec_uid_via_page_verified_identity_and_partial_retry(tmp_path):
    due_dec11 = json.dumps({
        'flame_infos': [{'days': 416, 'start': 1796918400, 'end': 1797004800, 'level': 'gray|normal', 'state': 2}],
        'update_time_ms': 1796831835991,
    })

    class SlowOwnerSecCDP(FakeMultiStreakCDP):
        def __init__(self, convs):
            super().__init__(convs)
            self.fail_conv3 = True

        async def evaluate(self, target, expression: str):
            res = await super().evaluate(target, expression)
            if isinstance(res, dict) and 'convId' in res:
                # Target 1 never hydrates opponentUserProfile.owner_sec_uid on first switch.
                if self.selected == _CONV_1:
                    res['ownerSecUid'] = ''
                if self.selected == _CONV_3 and self.fail_conv3:
                    res['editor'] = None
            return res

    convs = {
        _CONV_1: {
            'title': '示例好友A', 'creatorUid': _OWNER_UID,
            'peerSecUid': 'peer_1', 'sortOrder': '100', 'consecutiveChatData': due_dec11, 'editorEmpty': True,
        },
        _CONV_2: {
            'title': '示例好友B', 'creatorUid': _PEER_2_UID,
            'peerSecUid': 'peer_2', 'sortOrder': '200', 'consecutiveChatData': due_dec11, 'editorEmpty': True,
        },
        _CONV_3: {
            'title': '示例好友C', 'creatorUid': _OWNER_UID,
            'peerSecUid': 'peer_3', 'sortOrder': '300', 'consecutiveChatData': due_dec11, 'editorEmpty': True,
        },
    }
    state_file = tmp_path / 'multi_partial_state.json'
    targets = [
        StreakTargetConfig(
            conv_id=_CONV_1, owner_uid=_OWNER_UID, owner_sec_uid='owner_sec_me',
            peer_sec_uid='peer_1', display_title='示例好友A', state_file=state_file,
            auto_send_enabled=True, verify_timeout_s=0.02, verify_interval_s=0.01,
        ),
        StreakTargetConfig(
            conv_id=_CONV_2, owner_uid=_OWNER_UID, owner_sec_uid='owner_sec_me',
            peer_sec_uid='peer_2', display_title='示例好友B', state_file=state_file,
            auto_send_enabled=True, verify_timeout_s=0.02, verify_interval_s=0.01,
        ),
        StreakTargetConfig(
            conv_id=_CONV_3, owner_uid=_OWNER_UID, owner_sec_uid='owner_sec_me',
            peer_sec_uid='peer_3', display_title='示例好友C', state_file=state_file,
            auto_send_enabled=True, verify_timeout_s=0.02, verify_interval_s=0.01,
        ),
    ]
    cdp = SlowOwnerSecCDP(convs)
    svc = MultiDouyinStreakService(
        cdp, targets, state_file=state_file, auto_send_enabled=True,
        between_targets_s=0, wall=lambda: _TS_DEC11,
    )

    # First run: _CONV_1 defers (ownerSec empty) -> _CONV_2 verifies owner_sec_me & sends
    # -> _CONV_3 transiently unavailable -> retry pass sends _CONV_1 using verified owner_sec_me,
    # while _CONV_3 stays unavailable so overall MUST be 'due' (not 'sent_confirmed').
    res1 = await svc.renew_once()
    assert res1['status'] == 'due'
    assert set(cdp.sends) == {(_CONV_2, '1'), (_CONV_1, '1')}

    # Second run after _CONV_3 recovers: only _CONV_3 is sent (zero duplicates for 1 & 2) and overall completes.
    cdp.fail_conv3 = False
    res2 = await svc.renew_once()
    assert res2['status'] in ('sent_confirmed', 'renewed_confirmed')
    assert cdp.sends == [(_CONV_2, '1'), (_CONV_1, '1'), (_CONV_3, '1')]


async def test_renamed_friend_still_renews_when_unforgeable_ids_match_and_heal_closes_duplicate_tabs(tmp_path):
    due_dec11 = json.dumps({
        'flame_infos': [{'days': 416, 'start': 1796918400, 'end': 1797004800, 'level': 'gray|normal', 'state': 2}],
        'update_time_ms': 1796831835991,
    })

    class HealableCDP(FakeMultiStreakCDP):
        def __init__(self, convs):
            super().__init__(convs)
            self.targets = [
                {'id': 'tab-1', 'type': 'page', 'url': 'https://www.douyin.com/chat?isPopup=1', 'webSocketDebuggerUrl': 'ws://127.0.0.1:9224/cdp/page/1'},
                {'id': 'tab-dup', 'type': 'page', 'url': 'https://www.douyin.com/chat', 'webSocketDebuggerUrl': 'ws://127.0.0.1:9224/cdp/page/2'},
            ]
            self.closed: list[str] = []
            self.reloaded: list[str] = []

        async def close_target(self, target_id: str):
            self.closed.append(target_id)
            self.targets = [t for t in self.targets if t.get('id') != target_id]

        async def reload(self, target):
            self.reloaded.append(str(target))

    convs = {
        _CONV_1: {
            'title': '改名后的好友A', 'creatorUid': _OWNER_UID,
            'peerSecUid': 'peer_1', 'sortOrder': '100', 'consecutiveChatData': due_dec11, 'editorEmpty': True,
        },
    }
    state_file = tmp_path / 'rename_heal.json'
    targets = [
        StreakTargetConfig(
            conv_id=_CONV_1, owner_uid=_OWNER_UID, owner_sec_uid='owner_sec_me',
            peer_sec_uid='peer_1', display_title='旧名字好友A', state_file=state_file,
            auto_send_enabled=True, verify_timeout_s=0.02, verify_interval_s=0.01,
        ),
    ]
    cdp = HealableCDP(convs)
    svc = MultiDouyinStreakService(
        cdp, targets, state_file=state_file, auto_send_enabled=True,
        between_targets_s=0, wall=lambda: _TS_DEC11,
    )

    # Duplicate tabs fail closed in health_check and report chat_tabs=2
    h1 = await svc.health_check()
    assert h1['status'] == 'unavailable'
    assert h1['chat_tabs'] == 2

    # heal_browser closes duplicate tab safely (zero messages sent)
    healed = await svc.heal_browser(force_reload=False)
    assert cdp.closed == ['tab-dup']
    assert healed['chat_tabs'] == 1
    assert cdp.sends == []

    # After heal, renamed friend still renews because all 4 unforgeable IDs match
    res = await svc.renew_once()
    assert res['status'] in ('sent_confirmed', 'renewed_confirmed')
    assert cdp.sends == [(_CONV_1, '1')]
    assert '改名' in res['message'] and '改名后的好友A' in res['message']

    # Health check now reports unreplied_targets (since _RENEWED_CHAT_DATA is Dec 10, still gray on Dec 11)
    h2 = await svc.health_check()
    assert h2['chat_tabs'] == 1
    assert len(h2['unreplied_targets']) == 1


def test_evaluate_streak_data_recognizes_special_flame_levels_and_expired_schedule():
    """特殊皮肤/高等级火花（如 purple/gold/super）state=1 必须识别为已续；全过期计划识别为 broken_to_recover。"""
    purple_lit = json.dumps({
        'flame_infos': [{'days': 188, 'start': 1796832000, 'end': 1796918400, 'level': 'purple|super', 'state': 1}],
        'update_time_ms': 1796864400000,
    })
    due_dim = json.dumps({
        'flame_infos': [{'days': 188, 'start': 1796832000, 'end': 1796918400, 'level': 'dim|purple', 'state': 2}],
        'update_time_ms': 1796832000000,
    })
    assert evaluate_streak_data(purple_lit, now=_TS_DEC10)['status'] == 'already_renewed'
    assert evaluate_streak_data(due_dim, now=_TS_DEC10)['status'] == 'due'
    # 全部时段已过期（如断火数天后）不再落入模糊 unknown，明确归类为 broken_to_recover
    assert evaluate_streak_data(_SAMPLE_CHAT_DATA, now=_TS_DEC11 + 86400 * 3)['status'] == 'broken_to_recover'


async def test_broken_streak_continues_after_owner_confirmation_and_clears_when_lit(tmp_path):
    """火花断了未确认前不发；主人确认后立刻续并持续跨日重建，直到重新点亮后自动清除授权。"""
    broken_dec11 = json.dumps({
        'flame_infos': [{'days': 414, 'start': 1796918400, 'end': 1797004800, 'level': 'to_recover|normal', 'state': 3}],
        'update_time_ms': 1796831835991,
    })
    lit_dec11 = json.dumps({
        'flame_infos': [{'days': 415, 'start': 1796918400, 'end': 1797004800, 'level': 'normal|normal', 'state': 1}],
        'update_time_ms': 1796920000000,
    })

    class BrokenThenRebuildCDP(FakeMultiStreakCDP):
        def __init__(self, convs):
            super().__init__(convs)
            self.flip_on_send = False

        async def click_and_send_text(
            self, target, x: float, y: float, text: str, *, expected_conv_id: str = '', expected_date: str = ''
        ):
            self.sends.append((self.selected, text))
            cur = self.convs[self.selected]
            cur['sortOrder'] = str(int(cur['sortOrder']) + 100)
            if self.flip_on_send:
                cur['consecutiveChatData'] = lit_dec11

    convs = {
        _CONV_1: {
            'title': '好友甲', 'creatorUid': _OWNER_UID,
            'peerSecUid': 'peer_1', 'sortOrder': '100', 'consecutiveChatData': lit_dec11, 'editorEmpty': True,
        },
        _CONV_2: {
            'title': '好友乙', 'creatorUid': _OWNER_UID,
            'peerSecUid': 'peer_2', 'sortOrder': '200', 'consecutiveChatData': broken_dec11, 'editorEmpty': True,
        },
    }
    state_file = tmp_path / 'broken_confirm_state.json'
    targets = [
        StreakTargetConfig(
            conv_id=_CONV_1, owner_uid=_OWNER_UID, owner_sec_uid='owner_sec_me',
            peer_sec_uid='peer_1', display_title='好友甲', state_file=state_file,
            auto_send_enabled=True, verify_timeout_s=0.02, verify_interval_s=0.01,
        ),
        StreakTargetConfig(
            conv_id=_CONV_2, owner_uid=_OWNER_UID, owner_sec_uid='owner_sec_me',
            peer_sec_uid='peer_2', display_title='好友乙', state_file=state_file,
            auto_send_enabled=True, verify_timeout_s=0.02, verify_interval_s=0.01,
        ),
    ]
    cdp = BrokenThenRebuildCDP(convs)
    svc = MultiDouyinStreakService(cdp, targets, state_file=state_file, auto_send_enabled=True, between_targets_s=0, wall=lambda: _TS_DEC11)

    # 1) 未确认前：绝不发送，明确报告 broken_targets
    r_before = await svc.renew_once()
    assert r_before['status'] == 'broken_to_recover'
    assert r_before['broken_targets'] == ['好友乙']
    assert cdp.sends == []

    # 2) 主人确认后：立即给好友乙发送「1」尝试重燃/重建
    r_confirm = await svc.confirm_recover(target_query='好友乙')
    assert r_confirm['status'] == 'sent_confirmed'
    assert r_confirm['confirmed_recover_targets'] == ['好友乙']
    assert cdp.sends == [(_CONV_2, '1')]

    # 3) 次日即使抖音尚未恢复 flame_infos（空数据），因已确认重续仍会继续每日续火
    convs[_CONV_2]['consecutiveChatData'] = ''
    cdp.flip_on_send = True
    svc_day2 = MultiDouyinStreakService(
        cdp, targets, state_file=state_file, auto_send_enabled=True, between_targets_s=0,
        wall=lambda: _TS_DEC11 + 86400,
    )
    # 构造次日 lit 数据
    lit_dec12 = json.dumps({
        'flame_infos': [{'days': 1, 'start': 1797004800, 'end': 1797091200, 'level': 'normal|normal', 'state': 1}],
        'update_time_ms': 1797010000000,
    })
    convs[_CONV_1]['consecutiveChatData'] = lit_dec12
    orig_send = cdp.click_and_send_text

    async def send_day2(target, x, y, text, *, expected_conv_id='', expected_date=''):
        await orig_send(target, x, y, text, expected_conv_id=expected_conv_id, expected_date=expected_date)
        convs[_CONV_2]['consecutiveChatData'] = lit_dec12

    cdp.click_and_send_text = send_day2
    r_day2 = await svc_day2.renew_once()
    assert r_day2['status'] == 'renewed_confirmed'
    assert cdp.sends == [(_CONV_2, '1'), (_CONV_2, '1')]
    # 重新点亮后自动清除 recover_approved
    assert _CONV_2 not in (load_streak_state(state_file).get('recover_approved') or {})


async def test_pinned_chat_confirms_via_last_msg_id_and_presend_abort_retries_first_run(tmp_path):
    """验证置顶会话 sortOrder 不变时通过 lastMsgId/msgDomCount 确认发出，且 PreSendAbortedError 不锁 uncertain 而是同轮重试成功。"""
    from botheart.douyin_recovery_chrome import PreSendAbortedError

    due_dec11 = json.dumps({
        'flame_infos': [{'days': 200, 'start': 1796918400, 'end': 1797004800, 'level': 'gray|normal', 'state': 2}],
        'update_time_ms': 1796831835991,
    })

    class PinnedAndFlakyFocusCDP(FakeMultiStreakCDP):
        def __init__(self, convs):
            super().__init__(convs)
            self.focus_failed_once = False
            self.msg_ids = {_CONV_1: 'm-100', _CONV_2: 'm-200'}
            self.dom_counts = {_CONV_1: 10, _CONV_2: 10}

        async def evaluate(self, target, expression: str):
            res = await super().evaluate(target, expression)
            if isinstance(res, dict) and 'convId' in res:
                res['lastMsgId'] = self.msg_ids[self.selected]
                res['msgDomCount'] = self.dom_counts[self.selected]
            return res

        async def click_and_send_text(
            self, target, x: float, y: float, text: str, *, expected_conv_id: str = '', expected_date: str = ''
        ):
            if self.selected == _CONV_2 and not self.focus_failed_once:
                self.focus_failed_once = True
                raise PreSendAbortedError('Editor focus/readiness check failed before typing: focus_failed')
            self.sends.append((self.selected, text))
            # 模拟置顶会话：sortOrder 和 consecutiveChatData 都不变，但新消息 ID 与 DOM 计数增加
            self.msg_ids[self.selected] = f'm-new-{len(self.sends)}'
            self.dom_counts[self.selected] += 1

    convs = {
        _CONV_1: {
            'title': '置顶好友', 'creatorUid': _OWNER_UID,
            'peerSecUid': 'peer_1', 'sortOrder': '9999999999999', 'consecutiveChatData': due_dec11, 'editorEmpty': True,
        },
        _CONV_2: {
            'title': '首轮失焦好友', 'creatorUid': _OWNER_UID,
            'peerSecUid': 'peer_2', 'sortOrder': '200', 'consecutiveChatData': due_dec11, 'editorEmpty': True,
        },
    }
    state_file = tmp_path / 'pinned_retry_state.json'
    targets = [
        StreakTargetConfig(
            conv_id=_CONV_1, owner_uid=_OWNER_UID, owner_sec_uid='owner_sec_me',
            peer_sec_uid='peer_1', display_title='置顶好友', state_file=state_file,
            auto_send_enabled=True, verify_timeout_s=0.02, verify_interval_s=0.01,
        ),
        StreakTargetConfig(
            conv_id=_CONV_2, owner_uid=_OWNER_UID, owner_sec_uid='owner_sec_me',
            peer_sec_uid='peer_2', display_title='首轮失焦好友', state_file=state_file,
            auto_send_enabled=True, verify_timeout_s=0.02, verify_interval_s=0.01,
        ),
    ]
    cdp = PinnedAndFlakyFocusCDP(convs)
    svc = MultiDouyinStreakService(
        cdp, targets, state_file=state_file, auto_send_enabled=True, between_targets_s=0, wall=lambda: _TS_DEC11,
    )
    res = await svc.renew_once()
    assert res['status'] == 'sent_confirmed', f"两会话应全部首轮成功确认，实际={res}"
    assert cdp.sends == [(_CONV_1, '1'), (_CONV_2, '1')]

    # 同时验证 inspect_status：若某会话账本已是 renewed_confirmed 而左栏缓存仍滞后为 due，不得误判为待回复
    st_data = load_streak_state(state_file)
    st_data['by_conv'][_CONV_1]['status'] = 'renewed_confirmed'
    state_file.write_text(json.dumps(st_data, ensure_ascii=False), encoding='utf-8')
    insp = await svc.inspect_status()
    assert insp['unreplied_targets'] == ['首轮失焦好友(200天)']
    assert '已续 1' in insp['message']
