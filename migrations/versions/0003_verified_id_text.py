"""Make users.verified_id_number free text with no length limit or format check

Revision ID: 0003_verified_id_text
Revises: 0002_data_layer
Create Date: 2026-12-08 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0003_verified_id_text'
down_revision: Union[str, None] = '0002_data_layer'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        'users',
        'verified_id_number',
        existing_type=sa.String(length=100),
        type_=sa.Text(),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        'users',
        'verified_id_number',
        existing_type=sa.Text(),
        type_=sa.String(length=100),
        existing_nullable=False,
    )
