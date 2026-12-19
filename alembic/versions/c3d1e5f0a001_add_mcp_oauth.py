"""MCP OAuth: dynamic clients, grants, authorization codes and access tokens; only hashes are stored."""
from alembic import op
import sqlalchemy as sa

revision = 'c3d1e5f0a001'
down_revision = 'b12a7c04d002'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('oauth_clients',
        sa.Column('id', sa.String(), primary_key=True),
        sa.Column('client_name', sa.String()),
        sa.Column('client_secret_hash', sa.String(64)),
        sa.Column('token_endpoint_auth_method', sa.String(), nullable=False),
        sa.Column('redirect_uris', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
    )
    op.create_table('oauth_grants',
        sa.Column('id', sa.String(), primary_key=True),
        sa.Column('user_id', sa.String(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('client_id', sa.String(), sa.ForeignKey('oauth_clients.id', ondelete='CASCADE'), nullable=False),
        sa.Column('scopes', sa.JSON(), nullable=False),
        sa.Column('refresh_token_hash', sa.String(64), nullable=False, unique=True),
        sa.Column('refresh_expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('last_used_at', sa.DateTime(timezone=True)),
        sa.Column('revoked_at', sa.DateTime(timezone=True)),
    )
    op.create_index('ix_oauth_grants_user_id', 'oauth_grants', ['user_id'])
    op.create_index('ix_oauth_grants_client_id', 'oauth_grants', ['client_id'])
    op.create_table('oauth_authorization_codes',
        sa.Column('code_hash', sa.String(64), primary_key=True),
        sa.Column('client_id', sa.String(), sa.ForeignKey('oauth_clients.id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_id', sa.String(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('redirect_uri', sa.Text(), nullable=False),
        sa.Column('code_challenge', sa.String(128), nullable=False),
        sa.Column('scopes', sa.JSON(), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('used_at', sa.DateTime(timezone=True)),
        sa.Column('grant_id', sa.String(), sa.ForeignKey('oauth_grants.id', ondelete='CASCADE')),
    )
    op.create_table('oauth_access_tokens',
        sa.Column('token_hash', sa.String(64), primary_key=True),
        sa.Column('grant_id', sa.String(), sa.ForeignKey('oauth_grants.id', ondelete='CASCADE'), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_oauth_access_tokens_grant_id', 'oauth_access_tokens', ['grant_id'])


def downgrade():
    op.drop_index('ix_oauth_access_tokens_grant_id', table_name='oauth_access_tokens')
    op.drop_table('oauth_access_tokens')
    op.drop_table('oauth_authorization_codes')
    op.drop_index('ix_oauth_grants_client_id', table_name='oauth_grants')
    op.drop_index('ix_oauth_grants_user_id', table_name='oauth_grants')
    op.drop_table('oauth_grants')
    op.drop_table('oauth_clients')
