"""워크스페이스 관리 API(`http/workspace_admin.py`) — `/api/w/{workspace_id}/admin/**`. owner 만.

누가 들어오는가(owner 가 아니면 403 · 비멤버는 404)는 `test_api_auth.py` 가 라우트를 순회하며 본다. 여기는 들어온
owner 가 하는 일을 본다 — 멤버와 역할, 초대, 이름. 그리고 **자기 워크스페이스 밖의 것은 건드리지 못한다**는 것.
"""

from shorts_maker.accounts import invites, workspaces
from shorts_maker.db import store
from shorts_maker.http import server

from ..support import api_client, join, make_user, other_workspace
from .test_api_auth import EDITOR, NO_SUCH_UUID, OWNER, VIEWER, ApiAuthTestCase


class AdminTestCase(ApiAuthTestCase):
    def setUp(self):
        super().setUp()
        self.owner_id = self.login(OWNER)

    def member(self, role: str, **kwargs) -> str:
        user_id = make_user(self.url, **kwargs)
        join(self.url, self.workspace_id, user_id, role)
        return user_id

    def roles(self) -> dict:
        return {m["user_id"]: m["role"] for m in self.client.get("/api/admin/members").json()}


class MembersTest(AdminTestCase):
    def test_the_listing_shows_who_is_here_and_as_what(self):
        editor = self.member(EDITOR, name="편집자", email="editor@example.com")
        listed = {m["user_id"]: m for m in self.client.get("/api/admin/members").json()}
        self.assertEqual(set(listed), {self.owner_id, editor})
        self.assertEqual((listed[editor]["name"], listed[editor]["email"], listed[editor]["role"]),
                         ("편집자", "editor@example.com", EDITOR))

    def test_the_listing_holds_only_this_workspace(self):
        # 계정 쪽 테이블에는 정책이 없다. 조건을 빠뜨리면 남의 팀의 이메일이 나온다.
        theirs = other_workspace(self.url)
        stranger = make_user(self.url, email="stranger@example.com")
        join(self.url, theirs, stranger, OWNER)
        response = self.client.get("/api/admin/members")
        self.assertNotIn("stranger@example.com", response.text)
        self.assertNotIn(stranger, response.text)

    def test_the_listing_carries_no_hash(self):
        response = self.client.get("/api/admin/members")
        self.assertNotIn("password", response.text)
        self.assertNotIn("token", response.text)

    def test_changing_a_role(self):
        editor = self.member(EDITOR)
        response = self.client.patch(f"/api/admin/members/{editor}", json={"role": VIEWER})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.roles()[editor], VIEWER)
        self.assertEqual(self.client.patch(f"/api/admin/members/{editor}", json={"role": "admin"}).status_code, 422)

    def test_making_a_second_owner_then_stepping_down(self):
        editor = self.member(EDITOR)
        self.assertEqual(self.client.patch(f"/api/admin/members/{editor}", json={"role": OWNER}).status_code, 200)
        self.assertEqual(self.client.patch(f"/api/admin/members/{self.owner_id}", json={"role": EDITOR}).status_code, 200)
        # 내려간 순간부터 관리 라우터는 닫힌다 — 역할을 요청마다 읽는다.
        self.assertEqual(self.client.get("/api/admin/members").status_code, 403)

    def test_the_last_owner_cannot_step_down_or_be_removed(self):
        self.member(EDITOR)
        for response in (
            self.client.patch(f"/api/admin/members/{self.owner_id}", json={"role": EDITOR}),
            self.client.delete(f"/api/admin/members/{self.owner_id}"),
        ):
            self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.roles()[self.owner_id], OWNER)

    def test_removing_a_member_closes_the_workspace_to_them_at_once(self):
        editor = self.member(EDITOR)
        theirs = api_client(server.app, role=None, user_id=editor)
        self.assertEqual(theirs.get("/api/sources").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/admin/members/{editor}").status_code, 200)
        self.assertEqual(theirs.get("/api/sources").status_code, 404)
        # 계정은 남는다 — 소속만 사라졌다.
        self.assertEqual(theirs.get("/api/me/workspaces").json(), [])

    def test_someone_who_is_not_a_member_here_is_the_same_404_as_nobody(self):
        # 남의 워크스페이스의 멤버 id 를 알아도 이쪽에서 그 사람을 건드리지 못한다. 응답으로는 "없는 사람" 과 못 가른다.
        theirs = other_workspace(self.url)
        stranger = make_user(self.url)
        join(self.url, theirs, stranger, EDITOR)
        for method, body in (("PATCH", {"role": VIEWER}), ("DELETE", None)):
            answers = {
                (r.status_code, r.text) for r in (
                    self.client.request(method, f"/api/admin/members/{user_id}", json=body)
                    for user_id in (stranger, NO_SUCH_UUID)
                )
            }
            with self.subTest(method=method):
                self.assertEqual(len(answers), 1)
                self.assertEqual(next(iter(answers))[0], 404)
        self.assertEqual(self.client.delete("/api/admin/members/not-a-uuid").status_code, 404)
        with store.connect(self.url) as conn:
            self.assertEqual(workspaces.role_of(conn, theirs, stranger), EDITOR)

    def test_the_guest_account_cannot_be_promoted(self):
        guest = self.member(VIEWER, guest=True)
        response = self.client.patch(f"/api/admin/members/{guest}", json={"role": EDITOR})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.roles()[guest], VIEWER)


class InvitesTest(AdminTestCase):
    def create(self, **body):
        return self.client.post("/api/admin/invites", json={"role": EDITOR, **body})

    def test_the_token_comes_back_once_and_is_never_listed(self):
        made = self.create().json()
        self.assertEqual(len(made["token"]), 43)
        listing = self.client.get("/api/admin/invites")
        self.assertNotIn(made["token"], listing.text)
        self.assertNotIn("token", listing.text)
        listed = listing.json()[0]
        self.assertEqual((listed["id"], listed["role"], listed["usable"]), (made["id"], EDITOR, True))

    def test_the_link_it_makes_works(self):
        token = self.create(role=VIEWER).json()["token"]
        newcomer = api_client(server.app, role=None)
        joined = newcomer.post("/api/me/invites/accept", json={"token": token})
        self.assertEqual(joined.status_code, 200, joined.text)
        self.assertEqual(self.roles()[newcomer.user_id], VIEWER)
        self.assertFalse(self.client.get("/api/admin/invites").json()[0]["usable"])

    def test_an_invite_cannot_make_an_owner_and_its_life_is_bounded(self):
        for body in ({"role": OWNER}, {"days": 0}, {"days": invites.MAX_DAYS + 1}, {"role": "admin"}):
            with self.subTest(body=body):
                self.assertEqual(self.create(**body).status_code, 422)
        self.assertEqual(self.create(days=invites.MAX_DAYS).status_code, 200)

    def test_revoking_kills_the_link(self):
        made = self.create().json()
        self.assertEqual(self.client.delete(f"/api/admin/invites/{made['id']}").status_code, 200)
        self.assertEqual(self.client.post("/auth/invite", json={"token": made["token"]}).status_code, 404)
        # 이미 거둔 것을 다시 거두면 404 다.
        self.assertEqual(self.client.delete(f"/api/admin/invites/{made['id']}").status_code, 404)

    def test_another_workspaces_invite_is_the_same_404_as_none(self):
        theirs = other_workspace(self.url)
        their_owner = make_user(self.url)
        join(self.url, theirs, their_owner, OWNER)
        with store.connect(self.url) as conn:
            foreign = invites.create(conn, theirs, EDITOR, their_owner)
        answers = {
            (r.status_code, r.text)
            for r in (self.client.delete(f"/api/admin/invites/{iid}") for iid in (foreign["id"], NO_SUCH_UUID))
        }
        self.assertEqual(len(answers), 1)
        self.assertEqual(next(iter(answers))[0], 404)
        self.assertEqual(self.client.delete("/api/admin/invites/not-a-uuid").status_code, 404)
        self.assertEqual(self.client.post("/auth/invite", json={"token": foreign["token"]}).status_code, 200)
        # 목록에도 남의 초대는 없다.
        self.assertEqual(self.client.get("/api/admin/invites").json(), [])


class RenameTest(AdminTestCase):
    def test_renaming_the_workspace(self):
        response = self.client.patch("/api/admin/workspace", json={"name": "  새  이름 "})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["name"], "새 이름")
        self.assertEqual(self.client.get("/api/me/workspaces").json()[0]["name"], "새 이름")
        self.assertEqual(self.client.patch("/api/admin/workspace", json={"name": " "}).status_code, 400)

    def test_it_renames_only_the_workspace_in_the_address(self):
        theirs = other_workspace(self.url, name="남의 팀")
        self.client.patch("/api/admin/workspace", json={"name": "새 이름"})
        with store.connect(self.url) as conn:
            self.assertEqual(workspaces.get(conn, theirs)["name"], "남의 팀")


if __name__ == "__main__":
    import unittest

    unittest.main()
