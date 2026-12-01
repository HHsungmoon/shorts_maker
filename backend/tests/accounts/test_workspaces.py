"""워크스페이스와 소속(`accounts/workspaces.py`) — 만들기 · 역할 · 마지막 owner 지키기."""

import threading

from shorts_maker import accounts
from shorts_maker.accounts import workspaces
from shorts_maker.db import store
from shorts_maker.pipeline import templates

from ..support import DbTestCase, make_user

OWNER, EDITOR, VIEWER = workspaces.OWNER, workspaces.EDITOR, workspaces.VIEWER


class CreateTest(DbTestCase):
    def setUp(self):
        super().setUp()
        self.user_id = make_user(self.url, name="김")

    def test_the_creator_becomes_the_owner(self):
        made = workspaces.create(self.conn, "  우리  팀 ", self.user_id)
        self.assertEqual((made["name"], made["role"]), ("우리 팀", OWNER))
        self.assertEqual(workspaces.role_of(self.conn, made["id"], self.user_id), OWNER)
        self.assertIn(made["id"], [w["id"] for w in workspaces.of_user(self.conn, self.user_id)])

    def test_a_new_workspace_starts_with_the_two_seed_templates(self):
        # 019 는 기본 템플릿 둘을 테이블에 넣었다. 워크스페이스가 여럿이 되면서 "만들 때 복사" 가 됐다 —
        # 비어 있으면 숏폼 편집 화면이 고를 템플릿이 없다.
        made = workspaces.create(self.conn, "우리 팀", self.user_id)
        self.conn.commit()
        with store.use_workspace(made["id"]), store.connect(self.url) as conn:
            found = conn.execute("select name, kind, origin from templates order by id").fetchall()
        self.assertEqual([r["name"] for r in found], [name for name, _ in templates.SEEDS])
        self.assertEqual({(r["kind"], r["origin"]) for r in found}, {("card", "seed")})

    def test_the_seeds_do_not_leak_into_the_workspace_the_request_came_from(self):
        # 만드는 요청의 연결은 다른 워크스페이스(여기서는 테스트의 것)에 묶여 있다. 템플릿은 **새** 곳에만 생긴다.
        workspaces.create(self.conn, "우리 팀", self.user_id)
        self.conn.commit()
        with store.connect(self.url) as conn:
            self.assertEqual(conn.execute("select count(*) as n from templates").fetchone()["n"], 0)

    def test_the_connection_goes_back_to_its_own_workspace_after_the_commit(self):
        workspaces.create(self.conn, "우리 팀", self.user_id)
        self.conn.commit()
        mine = self.conn.execute("select current_setting('app.workspace_id', true) as id").fetchone()["id"]
        self.assertEqual(mine, store.current_workspace())

    def test_one_person_makes_at_most_three(self):
        for n in range(workspaces.MAX_CREATED):
            workspaces.create(self.conn, f"팀 {n}", self.user_id)
        with self.assertRaises(accounts.Conflict):
            workspaces.create(self.conn, "넷째", self.user_id)
        # 운영자의 CLI 는 세지 않는다.
        workspaces.create(self.conn, "넷째", self.user_id, enforce_limit=False)

    def test_the_guest_account_makes_none(self):
        with self.assertRaises(accounts.Refused):
            workspaces.create(self.conn, "방문자의 팀", make_user(self.url, guest=True))

    def test_names_are_bounded(self):
        for name in ("", "   ", "가" * 61):
            with self.subTest(name=name[:4]), self.assertRaises(accounts.AccountError):
                workspaces.create(self.conn, name, self.user_id)

    def test_the_default_name_fits_even_for_a_long_user_name(self):
        self.assertEqual(workspaces.default_name("김"), "김의 워크스페이스")
        workspaces.create(self.conn, workspaces.default_name("가" * 60), self.user_id)


class MemberTestCase(DbTestCase):
    def setUp(self):
        super().setUp()
        self.owner = make_user(self.url, name="주인")
        self.workspace_id = workspaces.create(self.conn, "우리 팀", self.owner)["id"]
        self.conn.commit()

    def member(self, role: str, **kwargs) -> str:
        user_id = make_user(self.url, **kwargs)
        workspaces.add_member(self.conn, self.workspace_id, user_id, role)
        self.conn.commit()
        return user_id


class MembershipTest(MemberTestCase):
    def test_adding_twice_is_a_conflict_not_a_role_change(self):
        user_id = self.member(VIEWER)
        with self.assertRaises(accounts.Conflict):
            workspaces.add_member(self.conn, self.workspace_id, user_id, OWNER)
        self.assertEqual(workspaces.role_of(self.conn, self.workspace_id, user_id), VIEWER)

    def test_unknown_things_are_missing(self):
        nobody = "00000000-0000-7000-8000-000000000000"
        with self.assertRaises(accounts.Missing):
            workspaces.add_member(self.conn, self.workspace_id, nobody, EDITOR)
        with self.assertRaises(accounts.Missing):
            workspaces.add_member(self.conn, nobody, make_user(self.url), EDITOR)
        with self.assertRaises(accounts.Missing):
            workspaces.set_role(self.conn, self.workspace_id, make_user(self.url), EDITOR)
        with self.assertRaises(accounts.Missing):
            workspaces.remove_member(self.conn, self.workspace_id, make_user(self.url))
        with self.assertRaises(accounts.AccountError):
            workspaces.add_member(self.conn, self.workspace_id, make_user(self.url), "admin")

    def test_the_guest_account_is_only_ever_a_viewer(self):
        # 🔴 누구나 들어오는 계정이다. viewer 밖의 역할을 주면 관리 라우터의 읽기(멤버의 이메일)가 열린다.
        guest = make_user(self.url, guest=True)
        for role in (OWNER, EDITOR):
            with self.subTest(role=role), self.assertRaises(accounts.Refused):
                workspaces.add_member(self.conn, self.workspace_id, guest, role)
        workspaces.add_member(self.conn, self.workspace_id, guest, VIEWER)
        with self.assertRaises(accounts.Refused):
            workspaces.set_role(self.conn, self.workspace_id, guest, EDITOR)

    def test_a_person_sees_only_the_workspaces_they_belong_to(self):
        elsewhere = workspaces.create(self.conn, "남의 팀", make_user(self.url))["id"]
        user_id = self.member(EDITOR)
        self.assertEqual(
            [(w["id"], w["role"]) for w in workspaces.of_user(self.conn, user_id)], [(self.workspace_id, EDITOR)]
        )
        self.assertNotIn(elsewhere, [w["id"] for w in workspaces.of_user(self.conn, user_id)])

    def test_the_member_listing_is_scoped_by_hand(self):
        # 계정 쪽 테이블에는 정책이 없다 — 조건을 빠뜨리면 전 워크스페이스의 멤버가 나온다.
        workspaces.create(self.conn, "남의 팀", make_user(self.url, email="stranger@example.com"))
        self.member(EDITOR, email="mate@example.com")
        emails = {m["email"] for m in workspaces.members(self.conn, self.workspace_id)}
        self.assertIn("mate@example.com", emails)
        self.assertNotIn("stranger@example.com", emails)

    def test_everything_counts_owners_so_the_operator_can_see_an_ownerless_one(self):
        found = {w["name"]: w for w in workspaces.everything(self.conn)}
        self.assertEqual((found["우리 팀"]["members"], found["우리 팀"]["owners"]), (1, 1))
        # reset_db 가 만든 워크스페이스에는 아무도 없다 — 027 의 "기본 워크스페이스" 가 그 상태로 시작한다.
        self.assertEqual((found["테스트 워크스페이스"]["members"], found["테스트 워크스페이스"]["owners"]), (0, 0))


class LastOwnerTest(MemberTestCase):
    """🔴 워크스페이스에는 owner 가 한 명 이상 있다. owner 가 없는 워크스페이스는 누구도 관리할 수 없다."""

    def test_the_last_owner_cannot_leave_or_step_down(self):
        self.member(EDITOR)
        with self.assertRaises(accounts.Conflict):
            workspaces.remove_member(self.conn, self.workspace_id, self.owner)
        for role in (EDITOR, VIEWER):
            with self.subTest(role=role), self.assertRaises(accounts.Conflict):
                workspaces.set_role(self.conn, self.workspace_id, self.owner, role)
        self.assertEqual(workspaces.role_of(self.conn, self.workspace_id, self.owner), OWNER)

    def test_with_a_second_owner_either_may_go(self):
        second = self.member(OWNER)
        workspaces.set_role(self.conn, self.workspace_id, self.owner, EDITOR)
        with self.assertRaises(accounts.Conflict):
            workspaces.remove_member(self.conn, self.workspace_id, second)
        workspaces.remove_member(self.conn, self.workspace_id, self.owner)

    def test_removing_someone_else_is_never_blocked_by_the_guard(self):
        editor = self.member(EDITOR)
        workspaces.remove_member(self.conn, self.workspace_id, editor)
        self.assertIsNone(workspaces.role_of(self.conn, self.workspace_id, editor))

    def test_two_owners_stepping_down_at_once_leave_one(self):
        # 🔴 세고 나서 고치는 사이의 틈. 잠그지 않으면 둘 다 "owner 가 둘이다" 를 보고 둘 다 내려간다.
        second = self.member(OWNER)
        gate, results = threading.Barrier(2), {}

        def step_down(user_id: str) -> None:
            with store.use_workspace(None):
                try:
                    with store.connect(self.url) as conn:
                        gate.wait(timeout=5)
                        workspaces.set_role(conn, self.workspace_id, user_id, EDITOR)
                    results[user_id] = "ok"
                except accounts.Conflict:
                    results[user_id] = "conflict"

        threads = [threading.Thread(target=step_down, args=(user_id,)) for user_id in (self.owner, second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(sorted(results.values()), ["conflict", "ok"])
        with store.connect(self.url) as conn:
            owners = [m for m in workspaces.members(conn, self.workspace_id) if m["role"] == OWNER]
        self.assertEqual(len(owners), 1)


class RenameTest(MemberTestCase):
    def test_rename(self):
        self.assertEqual(workspaces.rename(self.conn, self.workspace_id, " 새  이름 ")["name"], "새 이름")
        with self.assertRaises(accounts.AccountError):
            workspaces.rename(self.conn, self.workspace_id, "")
        with self.assertRaises(accounts.Missing):
            workspaces.rename(self.conn, "00000000-0000-7000-8000-000000000000", "이름")
