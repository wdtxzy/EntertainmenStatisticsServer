"""Authenticated text-only community. All mutations run inside context's transaction."""

import json
import re
import secrets
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query

from .community_policy import (
    PREFIX,
    TERMS,
    Actor,
    Agreement,
    Comment,
    Context,
    Decision,
    Edit,
    Kind,
    Limit,
    Mute,
    Post,
    Reason,
    Report,
    normalized,
)
from .observability import ObservedRoute

router = APIRouter(prefix=PREFIX, route_class=ObservedRoute, tags=["community"])
ID = Annotated[int, Path(gt=0, lt=2**63)]
Before = Annotated[int | None, Query(gt=0, lt=2**63)]
VISIBLE = """c.state IN ('visible','reported') AND NOT EXISTS
 (SELECT 1 FROM community_blocks b WHERE b.account_id=:me AND b.blocked_id=c.account_id)"""


def author(ctx: Context, uid: int) -> dict:
    row = ctx.db.execute(
        "SELECT display_name FROM prd_users WHERE user_id=?", (f"emby:{uid}",)
    ).fetchone()
    name = row[0] if row and row[0] else "影友"
    try:
        ctx.settings.check(name)
    except HTTPException:
        name = "影友"
    return {"id": uid, "nickname": name}


def view(ctx: Context, row: sqlite3.Row) -> dict:
    data = {
        key: row[key]
        for key in (
            "id",
            "account_id",
            "parent_id",
            "kind",
            "title",
            "body",
            "rating",
            "item",
            "state",
            "version",
            "created_at",
            "updated_at",
        )
    }
    uid = data.pop("account_id")
    data["author"] = author(ctx, uid)
    data["is_mine"] = uid == ctx.uid
    data["like_count"], data["liked"] = ctx.db.execute(
        """SELECT count(*),coalesce(max(account_id=?),0)
        FROM community_likes WHERE content_id=?""",
        (ctx.uid, row["id"]),
    ).fetchone()
    data["liked"] = bool(data["liked"])
    if row["parent_id"] is None:
        data["comment_count"] = ctx.db.execute(
            f"SELECT count(*) FROM community_content c WHERE parent_id=:id AND {VISIBLE}",
            {"id": row["id"], "me": ctx.uid},
        ).fetchone()[0]
    data["item"] = json.loads(row["item"]) if row["item"] else None
    return data


def get(
    ctx: Context, ident: int, comment: bool = False, *, access: str = "visible"
) -> sqlite3.Row:
    test = {"visible": VISIBLE, "owner": "c.account_id=:me", "admin": "1"}[access]
    row = ctx.db.execute(
        f"""SELECT c.* FROM community_content c WHERE c.id=:id
        AND (c.parent_id IS NOT NULL)=:comment AND state<>'deleted' AND {test}""",
        {"id": ident, "comment": comment, "me": ctx.uid},
    ).fetchone()
    if not row:
        raise HTTPException(404, "not_found")
    if comment and access == "visible":
        get(ctx, row["parent_id"])
    return row


def audit(
    ctx: Context,
    kind: str,
    ident: int,
    action: str,
    reason: str,
    *,
    automatic: bool = False,
) -> None:
    ctx.db.execute(
        "INSERT INTO community_actions(account_id,target_type,target_id,action,reason,created_at) VALUES(?,?,?,?,?,?)",
        (None if automatic else ctx.uid, kind, ident, action, reason, ctx.now),
    )


@router.get("/me")
def community_me(ctx: Actor) -> dict:
    return {
        "author": author(ctx, ctx.uid),
        "is_admin": ctx.uid in ctx.settings.admins,
        "terms_version": TERMS,
        "accepted": ctx.agreed(),
        "muted_until": ctx.mute_until(),
        "write_enabled": ctx.settings.write,
    }


@router.put("/me/terms")
def agree(ctx: Actor, payload: Agreement) -> dict:
    ctx.db.execute(
        "INSERT OR IGNORE INTO community_terms VALUES(?,?,?)",
        (ctx.uid, payload.version, ctx.now),
    )
    return community_me(ctx)


def detect(
    ctx: Context, body: str, parent: int | None = None, exclude: int = 0
) -> None:
    ctx.settings.check(body)
    for (other,) in ctx.db.execute(
        """SELECT body FROM community_content WHERE account_id=?
            AND parent_id IS ? AND id<>? AND updated_at>? AND state<>'deleted'""",
        (ctx.uid, parent, exclude, ctx.now - 86400),
    ):
        if normalized(body) == normalized(other):
            raise HTTPException(409, "duplicate_content")


def card(ctx: Context, post: Post) -> str | None:
    ctx.settings.check(post.title)
    if not post.item:
        return None
    item = post.item
    ctx.settings.check(item.title, item.subtitle)
    data = item.model_dump()
    if item.external_id:
        row = ctx.db.execute(
            "SELECT poster_url,title FROM home_tv_shows WHERE douban_id=?",
            (item.external_id,),
        ).fetchone()
        if row:
            data["title"] = row["title"]
            if row[0] and re.fullmatch(
                r"https://img[0-9]*\.doubanio\.com/[A-Za-z0-9/_-]+\.(?:jpg|jpeg|png|webp)",
                row[0],
            ):
                data["cover_url"] = row[0]
    return json.dumps(data, ensure_ascii=False)


@router.post("/posts", status_code=201)
def create_post(ctx: Actor, payload: Post) -> dict:
    ctx.publish()
    detect(ctx, payload.body)
    ctx.quota("post", 60, 2)
    ctx.quota("daily", 86400, 10)
    row = ctx.db.execute(
        """INSERT INTO community_content(account_id,kind,title,body,rating,item,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?) RETURNING *""",
        (
            ctx.uid,
            payload.kind,
            payload.title,
            payload.body,
            payload.rating,
            card(ctx, payload),
            ctx.now,
            ctx.now,
        ),
    ).fetchone()
    return view(ctx, row)


@router.patch("/posts/{id}")
def edit_post(ctx: Actor, id: ID, payload: Edit) -> dict:
    ctx.publish()
    old = get(ctx, id, access="owner")
    if old["state"] in ("hidden", "removed"):
        raise HTTPException(403, "moderated")
    if old["version"] != payload.version:
        raise HTTPException(409, "version_conflict")
    detect(ctx, payload.body, exclude=id)
    ctx.quota("edit", 3600, 20)
    row = ctx.db.execute(
        """UPDATE community_content SET kind=?,title=?,body=?,rating=?,item=?,
        updated_at=?,version=version+1 WHERE id=? RETURNING *""",
        (
            payload.kind,
            payload.title,
            payload.body,
            payload.rating,
            card(ctx, payload),
            ctx.now,
            id,
        ),
    ).fetchone()
    return view(ctx, row)


@router.get("/posts/{id}")
def post_detail(ctx: Actor, id: ID) -> dict:
    return view(ctx, get(ctx, id))


def page(ctx: Context, rows: list[sqlite3.Row], limit: int) -> dict:
    return {
        "items": [view(ctx, r) for r in rows[:limit]],
        "next_cursor": str(rows[limit - 1]["id"]) if len(rows) > limit else None,
    }


@router.get("/me/posts")
def my_posts(ctx: Actor, cursor: Before = None, limit: Limit = 20) -> dict:
    rows = ctx.db.execute(
        """SELECT * FROM community_content WHERE account_id=? AND state<>'deleted'
        AND parent_id IS NULL AND id<? ORDER BY id DESC LIMIT ?""",
        (ctx.uid, cursor or 2**63 - 1, limit + 1),
    ).fetchall()
    return page(ctx, rows, limit)


@router.get("/posts")
def posts(
    ctx: Actor,
    kind: Kind | None = None,
    sort: Literal["latest", "hot"] = "latest",
    cursor: Annotated[str | None, Query(max_length=64)] = None,
    limit: Limit = 20,
) -> dict:
    where = f"c.parent_id IS NULL AND (:kind IS NULL OR c.kind=:kind) AND {VISIBLE}"
    params: dict = {"me": ctx.uid, "kind": kind, "limit": limit + 1}
    if sort == "latest":
        if cursor is not None and (
            not re.fullmatch(r"[1-9][0-9]{0,18}", cursor) or int(cursor) >= 2**63
        ):
            raise HTTPException(422, "invalid_cursor")
        rows = ctx.db.execute(
            f"""SELECT c.* FROM community_content c WHERE {where}
            AND c.id<:before ORDER BY c.id DESC LIMIT :limit""",
            dict(params, before=int(cursor) if cursor else 2**63 - 1),
        ).fetchall()
        return page(ctx, rows, limit)
    # Freeze only the order, never the visibility or displayed content.
    if cursor is None:
        snapshot = secrets.token_hex(12)
        offset = -1
        ctx.db.execute(
            f"""INSERT OR REPLACE INTO community_hot
          SELECT :me,coalesce(:kind,''),:snapshot,json_group_array(id),:expires FROM (
            SELECT c.id FROM community_content c WHERE {where}
            ORDER BY (SELECT count(*) FROM community_likes l WHERE l.content_id=c.id) DESC,c.id DESC
          )""",
            dict(params, snapshot=snapshot, expires=ctx.now + 600),
        )
    else:
        match = re.fullmatch(r"([0-9a-f]{24}):([0-9]{1,18})", cursor)
        if not match:
            raise HTTPException(422, "invalid_cursor")
        snapshot, offset = match[1], int(match[2])
    frozen = ctx.db.execute(
        "SELECT ids FROM community_hot WHERE account_id=? AND filter=? AND snapshot=? AND expires_at>?",
        (ctx.uid, kind or "", snapshot, ctx.now),
    ).fetchone()
    if not frozen:
        raise HTTPException(409, "cursor_expired")
    rows = ctx.db.execute(
        f"""SELECT c.*,j.key AS position FROM json_each(:ids) j
      JOIN community_content c ON c.id=j.value WHERE j.key>:offset AND {where}
      ORDER BY j.key LIMIT :limit""",
        dict(params, ids=frozen[0], offset=offset),
    ).fetchall()
    result = page(ctx, rows, limit)
    if result["next_cursor"]:
        result["next_cursor"] = f"{snapshot}:{rows[limit - 1]['position']}"
    return result


@router.post("/posts/{id}/comments", status_code=201)
def create_comment(ctx: Actor, id: ID, payload: Comment) -> dict:
    ctx.publish()
    get(ctx, id)
    detect(ctx, payload.body, id)
    ctx.quota("comment", 60, 5)
    ctx.quota("comments_daily", 86400, 50)
    row = ctx.db.execute(
        """INSERT INTO community_content(account_id,parent_id,kind,body,created_at,updated_at)
        VALUES(?,?,'comment',?,?,?) RETURNING *""",
        (ctx.uid, id, payload.body, ctx.now, ctx.now),
    ).fetchone()
    return view(ctx, row)


@router.get("/posts/{id}/comments")
def comments(ctx: Actor, id: ID, cursor: Before = None, limit: Limit = 20) -> dict:
    get(ctx, id)
    rows = ctx.db.execute(
        f"""SELECT c.* FROM community_content c WHERE parent_id=:id AND {VISIBLE}
        AND id<:before ORDER BY id DESC LIMIT :limit""",
        {"me": ctx.uid, "id": id, "before": cursor or 2**63 - 1, "limit": limit + 1},
    ).fetchall()
    return page(ctx, rows, limit)


def scrub(ctx: Context, ident: int | None) -> dict:
    # Deleting a thread also removes its replies, likes and open reports.
    ctx.db.execute(
        """INSERT INTO community_deletions(content_id,deleted_at)
        WITH victims AS (SELECT id FROM community_content WHERE state<>'deleted'
          AND CASE WHEN :id IS NULL THEN account_id=:me ELSE id=:id END)
        SELECT id,:now FROM community_content WHERE state<>'deleted'
        AND (id IN victims OR parent_id IN victims)""",
        {"me": ctx.uid, "id": ident, "now": ctx.now},
    )
    victims = "SELECT id FROM community_content WHERE state<>'deleted' AND id IN (SELECT content_id FROM community_deletions)"
    ctx.db.execute(f"DELETE FROM community_likes WHERE content_id IN ({victims})")
    ctx.db.execute(
        f"""UPDATE community_reports SET detail=NULL,closed_at=coalesce(closed_at,?)
        WHERE target_type IN ('post','comment') AND target_id IN ({victims})""",
        (ctx.now,),
    )
    count = ctx.db.execute(
        f"""UPDATE community_content SET state='deleted',version=version+1,
        title=NULL,body='',rating=NULL,item=NULL,updated_at=? WHERE id IN ({victims})""",
        (ctx.now,),
    ).rowcount
    return {"deleted": count}


@router.delete("/posts/{id}")
def delete_post(ctx: Actor, id: ID) -> dict:
    get(ctx, id, access="owner")
    return scrub(ctx, id)


@router.delete("/comments/{id}")
def delete_comment(ctx: Actor, id: ID) -> dict:
    get(ctx, id, True, access="owner")
    return scrub(ctx, id)


@router.delete("/me/content")
def clear_community(ctx: Actor) -> dict:
    result = scrub(ctx, None)
    for table in (
        "community_likes",
        "community_terms",
        "community_blocks",
        "community_hot",
    ):
        ctx.db.execute(f"DELETE FROM {table} WHERE account_id=?", (ctx.uid,))
    ctx.db.execute(
        "UPDATE community_reports SET detail=NULL WHERE account_id=?", (ctx.uid,)
    )
    return result


def like(ctx: Context, id: int, comment: bool, add: bool) -> dict:
    get(ctx, id, comment)
    if add:
        ctx.db.execute(
            "INSERT OR IGNORE INTO community_likes VALUES(?,?)", (ctx.uid, id)
        )
    else:
        ctx.db.execute(
            "DELETE FROM community_likes WHERE account_id=? AND content_id=?",
            (ctx.uid, id),
        )
    count = ctx.db.execute(
        "SELECT count(*) FROM community_likes WHERE content_id=?", (id,)
    ).fetchone()[0]
    return {"like_count": count, "liked": add}


@router.put("/posts/{id}/like")
def like_post(ctx: Actor, id: ID) -> dict:
    return like(ctx, id, False, True)


@router.delete("/posts/{id}/like")
def unlike_post(ctx: Actor, id: ID) -> dict:
    return like(ctx, id, False, False)


@router.put("/comments/{id}/like")
def like_comment(ctx: Actor, id: ID) -> dict:
    return like(ctx, id, True, True)


@router.delete("/comments/{id}/like")
def unlike_comment(ctx: Actor, id: ID) -> dict:
    return like(ctx, id, True, False)


@router.put("/blocks/{id}")
def block(ctx: Actor, id: ID) -> dict:
    ctx.user(id)
    if ctx.uid == id:
        raise HTTPException(422, "self_target")
    ctx.db.execute("INSERT OR IGNORE INTO community_blocks VALUES(?,?)", (ctx.uid, id))
    return {"blocked": True}


@router.delete("/blocks/{id}")
def unblock(ctx: Actor, id: ID) -> dict:
    ctx.db.execute(
        "DELETE FROM community_blocks WHERE account_id=? AND blocked_id=?",
        (ctx.uid, id),
    )
    return {"blocked": False}


@router.get("/blocks")
def blocks(ctx: Actor) -> dict:
    return {
        "items": [
            author(ctx, r[0])
            for r in ctx.db.execute(
                "SELECT blocked_id FROM community_blocks WHERE account_id=? ORDER BY blocked_id",
                (ctx.uid,),
            )
        ]
    }


def submit_report(
    ctx: Context, kind: str, ident: int, version: int, reason: str, detail: str | None
) -> dict:
    old = ctx.db.execute(
        """SELECT id FROM community_reports WHERE account_id=? AND target_type=?
         AND target_id=? AND version=? AND closed_at IS NULL""",
        (ctx.uid, kind, ident, version),
    ).fetchone()
    if old:
        return {"id": old[0]}
    ctx.quota("report", 3600, 10)
    result = ctx.db.execute(
        """INSERT INTO community_reports(account_id,target_type,target_id,version,reason,detail,created_at)
        VALUES(?,?,?,?,?,?,?)""",
        (ctx.uid, kind, ident, version, reason, detail, ctx.now),
    )
    if kind in ("post", "comment"):
        total = ctx.db.execute(
            """SELECT count(DISTINCT account_id) FROM community_reports
            WHERE target_type=? AND target_id=? AND closed_at IS NULL""",
            (kind, ident),
        ).fetchone()[0]
        hide = total >= ctx.settings.threshold
        ctx.db.execute(
            "UPDATE community_content SET state=? WHERE id=?",
            ("hidden" if hide else "reported", ident),
        )
        if hide:
            audit(ctx, kind, ident, "hide", "threshold", automatic=True)
    return {"id": result.lastrowid}


@router.post("/reports")
def report(ctx: Actor, payload: Report) -> dict:
    kind, ident = payload.target_type, payload.target_id
    if kind == "user":
        ctx.user(ident)
        owner, version = ident, 0
    else:
        row = get(ctx, ident, kind == "comment")
        owner, version = row["account_id"], row["version"]
    if owner == ctx.uid:
        raise HTTPException(422, "self_target")
    return submit_report(ctx, kind, ident, version, payload.reason, payload.detail)


@router.post("/appeals")
def appeal(ctx: Actor, payload: Reason) -> dict:
    return submit_report(ctx, "appeal", ctx.uid, 0, "appeal", payload.reason)


def queue(ctx: Context, cursor: int | None, limit: int, actions: bool = False) -> dict:
    source = "community_actions" if actions else "community_reports"
    where = "1" if actions else "closed_at IS NULL"
    rows = ctx.db.execute(
        f"SELECT * FROM {source} WHERE {where} AND id<? ORDER BY id DESC LIMIT ?",
        (cursor or 2**63 - 1, limit + 1),
    ).fetchall()
    items = []
    for row in rows[:limit]:
        item = dict(row)
        if not actions:
            if row["target_type"] in ("post", "comment"):
                item["content"] = view(
                    ctx,
                    get(
                        ctx,
                        row["target_id"],
                        row["target_type"] == "comment",
                        access="admin",
                    ),
                )
            else:
                item["author"] = author(ctx, row["target_id"])
        items.append(item)
    return {
        "items": items,
        "next_cursor": str(rows[limit - 1]["id"]) if len(rows) > limit else None,
    }


@router.get("/admin/reports")
def reports(ctx: Actor, cursor: Before = None, limit: Limit = 20) -> dict:
    return queue(ctx, cursor, limit)


@router.get("/admin/actions")
def actions(ctx: Actor, cursor: Before = None, limit: Limit = 20) -> dict:
    return queue(ctx, cursor, limit, True)


def review_content(ctx: Context, id: int) -> sqlite3.Row:
    row = ctx.db.execute(
        "SELECT * FROM community_content WHERE id=? AND state<>'deleted'", (id,)
    ).fetchone()
    if not row:
        raise HTTPException(404, "not_found")
    return row


@router.get("/admin/content/{id}")
def inspect_content(ctx: Actor, id: ID) -> dict:
    return view(ctx, review_content(ctx, id))


@router.post("/admin/content/{id}")
def moderate(ctx: Actor, id: ID, payload: Decision) -> dict:
    row = review_content(ctx, id)
    if row["version"] != payload.version:
        raise HTTPException(409, "version_conflict")
    kind = "comment" if row["parent_id"] else "post"
    if payload.action == "dismiss" and row["state"] != "reported":
        raise HTTPException(409, "invalid_transition")
    state = {
        "hide": "hidden",
        "remove": "removed",
        "restore": "visible",
        "dismiss": "visible",
    }[payload.action]
    ctx.db.execute(
        "UPDATE community_content SET state=?,version=version+1,updated_at=? WHERE id=?",
        (state, ctx.now, id),
    )
    if payload.action != "hide":
        ctx.db.execute(
            "UPDATE community_reports SET closed_at=? WHERE target_type=? AND target_id=? AND closed_at IS NULL",
            (ctx.now, kind, id),
        )
    audit(ctx, kind, id, payload.action, payload.reason)
    return {"state": state, "version": payload.version + 1}


@router.post("/admin/reports/{id}/resolve")
def resolve(ctx: Actor, id: ID, payload: Reason) -> dict:
    row = ctx.db.execute(
        """UPDATE community_reports SET closed_at=? WHERE id=? AND closed_at IS NULL
         AND target_type IN ('user','appeal') RETURNING *""",
        (ctx.now, id),
    ).fetchone()
    if not row:
        raise HTTPException(404, "not_found")
    audit(ctx, "report", id, "resolve", payload.reason)
    return {"resolved": True}


@router.put("/admin/users/{id}/mute")
def mute(ctx: Actor, id: ID, payload: Mute) -> dict:
    ctx.user(id)
    until = ctx.now + payload.seconds
    ctx.db.execute(
        "INSERT OR REPLACE INTO community_mutes VALUES(?,?,?)",
        (id, until, payload.reason),
    )
    audit(ctx, "user", id, "mute", payload.reason)
    return {"muted_until": until}


@router.delete("/admin/users/{id}/mute")
def unmute(ctx: Actor, id: ID, payload: Reason) -> dict:
    ctx.user(id)
    ctx.db.execute("DELETE FROM community_mutes WHERE account_id=?", (id,))
    audit(ctx, "user", id, "unmute", payload.reason)
    return {"muted_until": None}
