"""take disconnected channels out of program defaults and unsent clips

Data only (2026-12-03): from now on disconnecting a channel does this (publish/channels.py
_forget_in_settings); this catches channels disconnected before, which left clips that could not
be approved ("연결되지 않은 채널입니다").

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-03
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0014'
down_revision: str | None = '0013'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NOT_SENT = ("DRAFT", "NOT_FOUND", "APPROVED", "RENDERING", "RENDERED", "UPLOAD_FAILED", "REJECTED")


def _ids(value) -> list[int]:
    if value is None:
        return []
    return list(json.loads(value) if isinstance(value, str) else value)


def upgrade() -> None:
    conn = op.get_bind()
    gone = {r[0] for r in conn.execute(sa.text("SELECT id FROM channels WHERE status = 'disconnected'"))}
    if not gone:
        return
    for pid, chans in conn.execute(sa.text("SELECT id, default_channels FROM program_profiles")).all():
        ids = _ids(chans)
        if gone & set(ids):
            conn.execute(sa.text("UPDATE program_profiles SET default_channels = :v WHERE id = :id"),
                         {"v": json.dumps([i for i in ids if i not in gone]), "id": pid})
    rows = conn.execute(sa.text(
        "SELECT m.clip_id, m.channel_ids FROM clip_metadata m JOIN clips c ON c.id = m.clip_id "
        "WHERE c.status IN :st"
    ).bindparams(sa.bindparam("st", expanding=True)), {"st": list(NOT_SENT)}).all()
    for clip_id, chans in rows:
        ids = _ids(chans)
        if gone & set(ids):
            conn.execute(sa.text("UPDATE clip_metadata SET channel_ids = :v WHERE clip_id = :id"),
                         {"v": json.dumps([i for i in ids if i not in gone]), "id": clip_id})


def downgrade() -> None:
    pass  # the removed ids are not kept
