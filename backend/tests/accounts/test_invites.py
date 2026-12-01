"""초대 링크(`accounts/invites.py`) — 만들기 · 미리보기 · 수락 · 거두기."""

import threading

from shorts_maker import accounts
from shorts_maker.accounts import invites, tokens, workspaces
from shorts_maker.db import store

from ..support import DbTestCase, make_user

EDITOR, VIEWER, OWNER = workspaces.EDITOR, workspaces.VIEWER, workspaces.OWNER


class InviteTestCase(DbTestCase):
    def setUp(self):
        super().setUp()
        self.owner = make_user(self.url, name="주인")
        self.workspace_id = workspaces.create(self.conn, "우리 팀", self.owner)["id"]
        self.conn.commit()

    def invite(self, role: str = EDITOR, days: int = invites.DEFAULT_DAYS, workspace_id: str | None = None) -> dict:
        made = invites.create(self.conn, workspace_id or self.workspace_id, role, self.owner, days)
        self.conn.commit()
        return made


class CreateTest(InviteTestCase):
    def test_the_token_is_handed_out_once_and_only_its_hash_is_kept(self):
        made = self.invite()
        stored = bytes(self.conn.execute("select token_hash from invites").fetchone()["token_hash"])
        self.assertEqual(stored, tokens.digest(made["token"]))
        listed = invites.list_for(self.conn, self.workspace_id)[0]
        self.assertNotIn("token", listed)
        self.assertNotIn("token_hash", listed)
        self.assertNotIn(made["token"], repr(listed))
        self.assertEqual((listed["id"], listed["role"], listed["usable"], listed["created_by_name"]),
                         (made["id"], EDITOR, True, "주인"))

    def test_an_invite_never_makes_an_owner(self):
        # owner 는 이미 owner 인 사람이 멤버를 올려서 만든다. 링크는 새 나갈 수 있다.
        with self.assertRaises(accounts.AccountError):
            invites.create(self.conn, self.workspace_id, OWNER, self.owner)

    def test_the_lifetime_is_bounded(self):
        for days in (0, -1, invites.MAX_DAYS + 1):
            with self.subTest(days=days), self.assertRaises(accounts.AccountError):
                invites.create(self.conn, self.workspace_id, EDITOR, self.owner, days)
        self.invite(days=invites.MAX_DAYS)

    def test_the_listing_is_scoped_by_hand(self):
        elsewhere = workspaces.create(self.conn, "남의 팀", make_user(self.url))["id"]
        self.invite(workspace_id=elsewhere)
        mine = self.invite()
        self.assertEqual([i["id"] for i in invites.list_for(self.conn, self.workspace_id)], [mine["id"]])


class PreviewTest(InviteTestCase):
    def test_it_shows_the_name_and_the_role_and_nothing_else(self):
        found = invites.preview(self.conn, self.invite(VIEWER)["token"])
        self.assertEqual(set(found), {"workspace", "role", "expires_at"})
        self.assertEqual((found["workspace"], found["role"]), ("우리 팀", VIEWER))

    def test_every_dead_link_looks_the_same(self):
        revoked, expired, used = self.invite(), self.invite(), self.invite()
        invites.revoke(self.conn, self.workspace_id, revoked["id"])
        self.conn.execute("update invites set expires_at = now() - interval '1 second' where id = %s", (expired["id"],))
        invites.accept(self.conn, used["token"], make_user(self.url))
        for token in (revoked["token"], expired["token"], used["token"], "made-up", "", None):
            with self.subTest(token=str(token)[:8]):
                self.assertIsNone(invites.preview(self.conn, token))


class AcceptTest(InviteTestCase):
    def test_accepting_joins_with_the_invited_role(self):
        user_id = make_user(self.url)
        joined = invites.accept(self.conn, self.invite(VIEWER)["token"], user_id)
        self.assertEqual(joined, {"id": self.workspace_id, "name": "우리 팀", "role": VIEWER})
        self.assertEqual(workspaces.role_of(self.conn, self.workspace_id, user_id), VIEWER)

    def test_a_link_works_once(self):
        token = self.invite()["token"]
        invites.accept(self.conn, token, make_user(self.url))
        with self.assertRaises(accounts.Missing):
            invites.accept(self.conn, token, make_user(self.url))
        self.assertFalse(invites.list_for(self.conn, self.workspace_id)[0]["usable"])

    def test_a_member_cannot_change_their_role_with_a_link(self):
        # owner 가 viewer 초대를 눌러 내려가지 않는다. 그리고 이미 멤버인 사람이 눌러도 링크는 **쓰이지 않는다**.
        token = self.invite(VIEWER)["token"]
        with self.assertRaises(accounts.Conflict):
            invites.accept(self.conn, token, self.owner)
        self.assertEqual(workspaces.role_of(self.conn, self.workspace_id, self.owner), OWNER)
        self.assertIsNotNone(invites.preview(self.conn, token))

    def test_the_guest_account_cannot_accept(self):
        # 둘러보기 계정이 초대를 수락하면 모든 방문자가 그 워크스페이스에 들어온다.
        token = self.invite(VIEWER)["token"]
        with self.assertRaises(accounts.Refused):
            invites.accept(self.conn, token, make_user(self.url, guest=True))
        self.assertIsNotNone(invites.preview(self.conn, token))

    def test_a_revoked_or_made_up_link_is_missing(self):
        made = self.invite()
        invites.revoke(self.conn, self.workspace_id, made["id"])
        for token in (made["token"], "made-up", None):
            with self.subTest(token=str(token)[:8]), self.assertRaises(accounts.Missing):
                invites.accept(self.conn, token, make_user(self.url))

    def test_two_people_pressing_one_link_at_once_let_one_in(self):
        # 🔴 확인과 사용 사이의 틈. 초대 행을 잠그지 않으면 한 번만 쓰는 링크로 둘이 들어온다.
        token = self.invite()["token"]
        people = [make_user(self.url), make_user(self.url)]
        gate, results = threading.Barrier(2), {}

        def press(user_id: str) -> None:
            try:
                with store.connect(self.url) as conn:
                    gate.wait(timeout=5)
                    invites.accept(conn, token, user_id)
                results[user_id] = "in"
            except accounts.Missing:
                results[user_id] = "used"

        threads = [threading.Thread(target=press, args=(user_id,)) for user_id in people]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(sorted(results.values()), ["in", "used"])
        with store.connect(self.url) as conn:
            self.assertEqual(len(workspaces.members(conn, self.workspace_id)), 2)  # 주인 + 한 명


class RevokeTest(InviteTestCase):
    def test_revoking_needs_the_workspace_it_belongs_to(self):
        # 🔴 남의 워크스페이스의 초대 id 를 알아도 거두지 못한다.
        elsewhere = workspaces.create(self.conn, "남의 팀", make_user(self.url))["id"]
        theirs = self.invite(workspace_id=elsewhere)
        with self.assertRaises(accounts.Missing):
            invites.revoke(self.conn, self.workspace_id, theirs["id"])
        self.assertIsNotNone(invites.preview(self.conn, theirs["token"]))
        invites.revoke(self.conn, elsewhere, theirs["id"])
        with self.assertRaises(accounts.Missing):
            invites.revoke(self.conn, elsewhere, theirs["id"])
