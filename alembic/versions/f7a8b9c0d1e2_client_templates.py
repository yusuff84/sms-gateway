"""client-owned SMS templates (sms_templates.api_key_id, updated_at)

Revision ID: f7a8b9c0d1e2
Revises: e4f1b2c3d5a6
Create Date: 2026-12-14 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f7a8b9c0d1e2'
down_revision: Union[str, Sequence[str], None] = 'e4f1b2c3d5a6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("sms_templates")}
    if "api_key_id" in cols and "updated_at" in cols:
        return
    with op.batch_alter_table('sms_templates', schema=None) as batch_op:
        if "api_key_id" not in cols:
            batch_op.add_column(sa.Column('api_key_id', sa.Integer(), nullable=True))
            batch_op.create_index(batch_op.f('ix_sms_templates_api_key_id'), ['api_key_id'], unique=False)
            batch_op.create_foreign_key('fk_sms_templates_api_key_id', 'api_keys', ['api_key_id'], ['id'], ondelete='CASCADE')
        if "updated_at" not in cols:
            batch_op.add_column(sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('sms_templates', schema=None) as batch_op:
        batch_op.drop_constraint('fk_sms_templates_api_key_id', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_sms_templates_api_key_id'))
        batch_op.drop_column('updated_at')
        batch_op.drop_column('api_key_id')
