"""add_device_provisioning (enrollment codes + device hardware info)

Revision ID: e4f1b2c3d5a6
Revises: dc233a7e5221
Create Date: 2026-12-09 18:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e4f1b2c3d5a6'
down_revision: Union[str, Sequence[str], None] = 'dc233a7e5221'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Idempotent: the app's startup create_all() may already have created the new table / columns
    insp = sa.inspect(op.get_bind())
    existing_tables = set(insp.get_table_names())
    device_cols = {c["name"] for c in insp.get_columns("devices")}

    if "enrollment_codes" in existing_tables:
        _upgrade_devices(device_cols)
        return

    op.create_table(
        'enrollment_codes',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('code', sa.String(length=16), nullable=False),
        sa.Column('label', sa.String(length=100), nullable=False),
        sa.Column('source', sa.String(length=16), server_default='qr', nullable=False),
        sa.Column('max_uses', sa.Integer(), nullable=True),
        sa.Column('uses', sa.Integer(), server_default='0', nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('is_active', sa.Boolean(), server_default='1', nullable=False),
        sa.Column('name_prefix', sa.String(length=60), nullable=True),
        sa.Column('max_hourly_per_sim', sa.Integer(), server_default='30', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('enrollment_codes', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_enrollment_codes_id'), ['id'], unique=False)
        batch_op.create_index(batch_op.f('ix_enrollment_codes_code'), ['code'], unique=True)

    _upgrade_devices(device_cols)


def _upgrade_devices(device_cols: set) -> None:
    new_cols = [
        sa.Column('hardware_id', sa.String(length=64), nullable=True),
        sa.Column('model', sa.String(length=100), nullable=True),
        sa.Column('android_version', sa.String(length=20), nullable=True),
        sa.Column('app_version', sa.String(length=20), nullable=True),
        sa.Column('enrolled_via', sa.String(length=16), nullable=True),
    ]
    missing = [c for c in new_cols if c.name not in device_cols]
    if not missing:
        return
    with op.batch_alter_table('devices', schema=None) as batch_op:
        for col in missing:
            batch_op.add_column(col)
        if 'hardware_id' not in device_cols:
            batch_op.create_index(batch_op.f('ix_devices_hardware_id'), ['hardware_id'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('devices', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_devices_hardware_id'))
        batch_op.drop_column('enrolled_via')
        batch_op.drop_column('app_version')
        batch_op.drop_column('android_version')
        batch_op.drop_column('model')
        batch_op.drop_column('hardware_id')

    with op.batch_alter_table('enrollment_codes', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_enrollment_codes_code'))
        batch_op.drop_index(batch_op.f('ix_enrollment_codes_id'))
    op.drop_table('enrollment_codes')
