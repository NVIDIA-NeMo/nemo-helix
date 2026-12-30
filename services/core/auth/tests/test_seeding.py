# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for auth service seeding logic."""

import re
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nhx.common.entities import SYSTEM_WORKSPACE, EntityConflictError, EntityNotFoundError, ListResponse, PaginationInfo
from nhx.common.entities.constants import NAME_PATTERN
from nhx.core.auth.app.seeding import (
    DEFAULT_WORKSPACE_ROLE,
    PLATFORM_ADMIN_ROLE,
    SYSTEM_WORKSPACE_ROLE,
    WILDCARD_PRINCIPAL,
    WORKSPACE_CREATOR_ROLE,
    _generate_binding_name,
    run_seeding,
    seed_default_workspace_editor,
    seed_platform_admin,
    seed_system_workspace_viewer,
    seed_workspace_creator,
)
from nhx.core.auth.entities import RoleBindingEntity


class TestGenerateBindingName:
    """Tests for binding name generation."""

    def test_basic_email(self):
        """Test binding name generation with a basic email."""
        name = _generate_binding_name("user@example.com", "system", "HelixAdmin")
        assert name == "user-example-com-system-helixadmin"

    def test_complex_email(self):
        """Test binding name generation with a complex email."""
        name = _generate_binding_name("admin.user@sub.domain.nvidia.com", "default", "Admin")
        assert name == "admin-user-sub-domain-nvidia-com-default-admin"

    def test_wildcard_principal(self):
        """Test binding name generation with wildcard principal."""
        name = _generate_binding_name("*", "default", "Editor")
        assert name == "wildcard-default-editor"

    def test_wildcard_principal_system_workspace(self):
        """Test binding name generation with wildcard principal for system workspace."""
        name = _generate_binding_name("*", "system", "Viewer")
        assert name == "wildcard-system-viewer"


def _binding_page(
    *bindings: RoleBindingEntity, page: int = 1, total_pages: int = 1, total_results: int | None = None
) -> ListResponse[RoleBindingEntity]:
    return ListResponse(
        data=list(bindings),
        pagination=PaginationInfo(
            page=page,
            page_size=100,
            current_page_size=len(bindings),
            total_pages=total_pages,
            total_results=len(bindings) if total_results is None else total_results,
        ),
    )


def _admin_binding(name: str, principal: str, *, revoked: bool = False) -> RoleBindingEntity:
    now = datetime.now(timezone.utc)
    return RoleBindingEntity(
        name=name,
        workspace=SYSTEM_WORKSPACE,
        principal=principal,
        role=PLATFORM_ADMIN_ROLE,
        granted_by="system",
        granted_at=now,
        revoked_at=now if revoked else None,
    )


class TestSeedHelixAdmin:
    """Tests for platform admin seeding."""

    @pytest.fixture
    def mock_entity_client(self):
        """Create a mock entity client with no existing grants."""
        client = MagicMock()
        client.list = AsyncMock(return_value=_binding_page())
        client.create = AsyncMock()
        return client

    @pytest.fixture
    def mock_config_with_admin(self):
        """Mock config with admin_email set."""
        config = MagicMock()
        config.admin_email = "admin@nvidia.com"
        return config

    @pytest.fixture
    def mock_config_no_admin(self):
        """Mock config without admin_email."""
        config = MagicMock()
        config.admin_email = None
        return config

    @pytest.mark.asyncio
    async def test_seed_creates_role_binding(self, mock_entity_client, mock_config_with_admin):
        """Test that seeding creates the role binding entity when it doesn't exist."""
        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config_with_admin):
            result = await seed_platform_admin(mock_entity_client)

        assert result is True
        mock_entity_client.list.assert_awaited_once_with(
            RoleBindingEntity,
            workspace=SYSTEM_WORKSPACE,
            filter_obj={"principal": "admin@nvidia.com", "role": PLATFORM_ADMIN_ROLE},
            page=1,
        )
        mock_entity_client.create.assert_called_once()

        # Verify the created entity
        created_entity = mock_entity_client.create.call_args[0][0]
        assert isinstance(created_entity, RoleBindingEntity)
        assert created_entity.name == "admin-nvidia-com-system-helixadmin"
        assert created_entity.workspace == SYSTEM_WORKSPACE
        assert created_entity.principal == "admin@nvidia.com"
        assert created_entity.role == PLATFORM_ADMIN_ROLE
        assert created_entity.granted_by == "system"
        assert created_entity.revoked_at is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("first_digit", "expected_name"),
        [("0", "rb-e8ee239fa418bc40b259a736"), ("1", "rb-bc8c5d8c4a947bdcc0553fe0")],
    )
    async def test_seed_digit_leading_oid_is_valid_and_idempotent(
        self, mock_entity_client, mock_config_with_admin, first_digit: str, expected_name: str
    ):
        principal = f"{first_digit}1234567-89ab-4cde-8123-456789abcdef"
        mock_config_with_admin.admin_email = principal
        bindings: dict[str, RoleBindingEntity] = {}

        async def list_bindings(
            entity_type: type[RoleBindingEntity], *, workspace: str, filter_obj: dict[str, str], page: int
        ) -> ListResponse[RoleBindingEntity]:
            assert entity_type is RoleBindingEntity
            assert workspace == SYSTEM_WORKSPACE
            assert filter_obj == {"principal": principal, "role": PLATFORM_ADMIN_ROLE}
            assert page == 1
            return _binding_page(*bindings.values())

        async def create_binding(binding: RoleBindingEntity) -> RoleBindingEntity:
            assert re.fullmatch(NAME_PATTERN, binding.name)
            bindings[binding.name] = binding
            return binding

        mock_entity_client.list.side_effect = list_bindings
        mock_entity_client.create.side_effect = create_binding
        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config_with_admin):
            assert await seed_platform_admin(mock_entity_client) is True
            assert await seed_platform_admin(mock_entity_client) is True

        mock_entity_client.create.assert_awaited_once()
        (binding,) = bindings.values()
        assert binding.principal == principal
        assert binding.role == PLATFORM_ADMIN_ROLE
        assert binding.name == expected_name

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["01234567-89ab-4cde-8123-456789abcdef-system-helixadmin", "bootstrap-admin"])
    @pytest.mark.parametrize("revoked", [False, True])
    async def test_seed_respects_existing_oid_binding(
        self, mock_entity_client, mock_config_with_admin, name: str, revoked: bool
    ):
        principal = "01234567-89ab-4cde-8123-456789abcdef"
        mock_config_with_admin.admin_email = principal
        mock_entity_client.list.return_value = _binding_page(_admin_binding(name, principal, revoked=revoked))

        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config_with_admin):
            assert await seed_platform_admin(mock_entity_client) is (not revoked)

        mock_entity_client.list.assert_awaited_once_with(
            RoleBindingEntity,
            workspace=SYSTEM_WORKSPACE,
            filter_obj={"principal": principal, "role": PLATFORM_ADMIN_ROLE},
            page=1,
        )
        mock_entity_client.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_seed_recognizes_active_regrant_after_revoked_binding(
        self, mock_entity_client, mock_config_with_admin
    ):
        principal = "01234567-89ab-4cde-8123-456789abcdef"
        mock_config_with_admin.admin_email = principal
        revoked = _admin_binding(f"{principal}-system-helixadmin", principal, revoked=True)
        active = _admin_binding("rb-e8ee239fa418bc40b259a736", principal)
        mock_entity_client.list.side_effect = [
            _binding_page(revoked, page=1, total_pages=2, total_results=101),
            _binding_page(active, page=2, total_pages=2, total_results=101),
        ]

        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config_with_admin):
            assert await seed_platform_admin(mock_entity_client) is True

        assert [call.kwargs["page"] for call in mock_entity_client.list.await_args_list] == [1, 2]
        mock_entity_client.create.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("matching_grant", ["active", "revoked", "missing"])
    async def test_seed_verifies_grant_after_create_conflict(
        self, mock_entity_client, mock_config_with_admin, matching_grant: str
    ):
        existing = _admin_binding(
            "admin-nvidia-com-system-helixadmin", "admin@nvidia.com", revoked=matching_grant == "revoked"
        )
        after_conflict = _binding_page() if matching_grant == "missing" else _binding_page(existing)
        mock_entity_client.list.side_effect = [_binding_page(), after_conflict]
        mock_entity_client.create.side_effect = EntityConflictError("Already exists")

        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config_with_admin):
            assert await seed_platform_admin(mock_entity_client) is (matching_grant == "active")

        assert mock_entity_client.list.await_count == 2
        mock_entity_client.create.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_seed_skips_when_no_admin_email(self, mock_entity_client, mock_config_no_admin):
        """Test that seeding is skipped when no admin_email is configured."""
        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config_no_admin):
            result = await seed_platform_admin(mock_entity_client)

        assert result is False
        mock_entity_client.list.assert_not_awaited()
        mock_entity_client.create.assert_not_called()


class TestSeedDefaultWorkspaceEditor:
    """Tests for default workspace Editor seeding."""

    @pytest.fixture
    def mock_entity_client(self):
        """Create a mock entity client with get raising NotFound (new binding case)."""
        client = MagicMock()
        client.get = AsyncMock(side_effect=EntityNotFoundError("Not found"))
        client.create = AsyncMock()
        return client

    @pytest.fixture
    def mock_config(self):
        """Mock config with default_workspace set."""
        config = MagicMock()
        config.default_workspace = "default"
        return config

    @pytest.mark.asyncio
    async def test_seed_creates_wildcard_editor_binding(self, mock_entity_client, mock_config):
        """Test that seeding creates the wildcard Editor binding."""
        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config):
            result = await seed_default_workspace_editor(mock_entity_client)

        assert result is True
        mock_entity_client.create.assert_called_once()

        # Verify the created entity
        created_entity = mock_entity_client.create.call_args[0][0]
        assert isinstance(created_entity, RoleBindingEntity)
        assert created_entity.workspace == "default"
        assert created_entity.principal == WILDCARD_PRINCIPAL
        assert created_entity.role == DEFAULT_WORKSPACE_ROLE
        assert created_entity.granted_by == "system"

    @pytest.mark.asyncio
    async def test_seed_handles_existing_binding(self, mock_config):
        """Test that seeding returns True when binding already exists."""
        mock_entity_client = MagicMock()
        existing_binding = MagicMock()
        existing_binding.revoked_at = None
        mock_entity_client.get = AsyncMock(return_value=existing_binding)
        mock_entity_client.create = AsyncMock()

        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config):
            result = await seed_default_workspace_editor(mock_entity_client)

        assert result is True
        mock_entity_client.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_seed_uses_configured_workspace(self, mock_entity_client):
        """Test that seeding uses the configured default_workspace."""
        mock_config = MagicMock()
        mock_config.default_workspace = "my-custom-workspace"

        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config):
            result = await seed_default_workspace_editor(mock_entity_client)

        assert result is True
        created_entity = mock_entity_client.create.call_args[0][0]
        assert created_entity.workspace == "my-custom-workspace"

    @pytest.mark.asyncio
    async def test_seed_treats_revoked_binding_as_intentional_override(self, mock_config):
        """Test that a revoked wildcard binding is not recreated or treated as failure."""
        mock_entity_client = MagicMock()
        existing_binding = MagicMock()
        existing_binding.revoked_at = datetime.now(timezone.utc)
        mock_entity_client.get = AsyncMock(return_value=existing_binding)
        mock_entity_client.create = AsyncMock()

        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config):
            result = await seed_default_workspace_editor(mock_entity_client)

        assert result is True
        mock_entity_client.create.assert_not_called()


class TestSeedSystemWorkspaceViewer:
    """Tests for system workspace Viewer seeding."""

    @pytest.fixture
    def mock_entity_client(self):
        """Create a mock entity client with get raising NotFound (new binding case)."""
        client = MagicMock()
        client.get = AsyncMock(side_effect=EntityNotFoundError("Not found"))
        client.create = AsyncMock()
        return client

    @pytest.mark.asyncio
    async def test_seed_creates_wildcard_viewer_binding(self, mock_entity_client):
        """Test that seeding creates the wildcard Viewer binding for system workspace."""
        result = await seed_system_workspace_viewer(mock_entity_client)

        assert result is True
        mock_entity_client.create.assert_called_once()

        # Verify the created entity
        created_entity = mock_entity_client.create.call_args[0][0]
        assert isinstance(created_entity, RoleBindingEntity)
        assert created_entity.workspace == SYSTEM_WORKSPACE
        assert created_entity.principal == WILDCARD_PRINCIPAL
        assert created_entity.role == SYSTEM_WORKSPACE_ROLE
        assert created_entity.granted_by == "system"

    @pytest.mark.asyncio
    async def test_seed_handles_existing_binding(self):
        """Test that seeding returns True when binding already exists."""
        mock_entity_client = MagicMock()
        existing_binding = MagicMock()
        existing_binding.revoked_at = None
        mock_entity_client.get = AsyncMock(return_value=existing_binding)
        mock_entity_client.create = AsyncMock()

        result = await seed_system_workspace_viewer(mock_entity_client)

        assert result is True
        mock_entity_client.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_seed_handles_concurrent_creation(self, mock_entity_client):
        """Test that seeding handles concurrent creation by another instance."""
        mock_entity_client.create.side_effect = EntityConflictError("Already exists")

        result = await seed_system_workspace_viewer(mock_entity_client)

        assert result is True


class TestSeedWorkspaceCreator:
    """Tests for system workspace WorkspaceCreator seeding."""

    @pytest.fixture
    def mock_entity_client(self):
        """Create a mock entity client with get raising NotFound (new binding case)."""
        client = MagicMock()
        client.get = AsyncMock(side_effect=EntityNotFoundError("Not found"))
        client.create = AsyncMock()
        return client

    @pytest.mark.asyncio
    async def test_seed_creates_wildcard_workspace_creator_binding(self, mock_entity_client):
        """Test that seeding creates the wildcard WorkspaceCreator binding."""
        result = await seed_workspace_creator(mock_entity_client)

        assert result is True
        mock_entity_client.create.assert_called_once()

        created_entity = mock_entity_client.create.call_args[0][0]
        assert isinstance(created_entity, RoleBindingEntity)
        assert created_entity.workspace == SYSTEM_WORKSPACE
        assert created_entity.principal == WILDCARD_PRINCIPAL
        assert created_entity.role == WORKSPACE_CREATOR_ROLE
        assert created_entity.name == "wildcard-system-workspacecreator"
        assert created_entity.granted_by == "system"

    @pytest.mark.asyncio
    async def test_seed_handles_existing_binding(self):
        """Test that seeding returns True when binding already exists."""
        mock_entity_client = MagicMock()
        existing_binding = MagicMock()
        existing_binding.revoked_at = None
        mock_entity_client.get = AsyncMock(return_value=existing_binding)
        mock_entity_client.create = AsyncMock()

        result = await seed_workspace_creator(mock_entity_client)

        assert result is True
        mock_entity_client.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_seed_treats_revoked_binding_as_intentional_override(self):
        """Test that a revoked WorkspaceCreator wildcard binding is preserved."""
        mock_entity_client = MagicMock()
        existing_binding = MagicMock()
        existing_binding.revoked_at = datetime.now(timezone.utc)
        mock_entity_client.get = AsyncMock(return_value=existing_binding)
        mock_entity_client.create = AsyncMock()

        result = await seed_workspace_creator(mock_entity_client)

        assert result is True
        mock_entity_client.create.assert_not_called()


class TestRunSeeding:
    """Tests for the main seeding entry point."""

    @pytest.fixture
    def mock_entity_client(self):
        """Create a mock entity client."""
        client = MagicMock()
        client.get = AsyncMock(side_effect=EntityNotFoundError("Not found"))
        client.list = AsyncMock(return_value=_binding_page())
        client.create = AsyncMock()
        return client

    @pytest.fixture
    def mock_config_with_admin(self):
        """Mock config with admin_email and default_workspace set."""
        config = MagicMock()
        config.admin_email = "admin@test.com"
        config.default_workspace = "default"
        return config

    @pytest.fixture
    def mock_config_no_admin(self):
        """Mock config without admin_email."""
        config = MagicMock()
        config.admin_email = None
        config.default_workspace = "default"
        return config

    @pytest.mark.asyncio
    async def test_run_seeding_returns_true_on_success(self, mock_entity_client, mock_config_with_admin):
        """Test that run_seeding returns True when all seeding succeeds."""
        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config_with_admin):
            result = await run_seeding(mock_entity_client)

        assert result is True
        # Should create: platform admin + default workspace editor + system workspace viewer + workspace creator
        assert mock_entity_client.create.call_count == 4

    @pytest.mark.asyncio
    async def test_run_seeding_seeds_wildcard_bindings_without_admin(self, mock_entity_client, mock_config_no_admin):
        """Test that run_seeding seeds wildcard bindings even without admin_email."""
        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config_no_admin):
            result = await run_seeding(mock_entity_client)

        assert result is True
        # Should create: default workspace editor + system workspace viewer + workspace creator (no platform admin)
        assert mock_entity_client.create.call_count == 3

    @pytest.mark.asyncio
    async def test_run_seeding_returns_false_on_platform_admin_failure(self, mock_config_with_admin):
        """Test that run_seeding returns False when platform admin seeding fails."""
        mock_entity_client = MagicMock()
        mock_entity_client.list = AsyncMock(return_value=_binding_page())
        mock_entity_client.create = AsyncMock(side_effect=Exception("Database error"))

        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config_with_admin):
            result = await run_seeding(mock_entity_client)

        assert result is False

    @pytest.mark.asyncio
    async def test_run_seeding_returns_false_on_wildcard_failure(self, mock_config_no_admin):
        """Test that run_seeding returns False when wildcard seeding fails."""
        mock_entity_client = MagicMock()
        mock_entity_client.get = AsyncMock(side_effect=EntityNotFoundError("Not found"))
        mock_entity_client.create = AsyncMock(side_effect=Exception("Database error"))

        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config_no_admin):
            result = await run_seeding(mock_entity_client)

        assert result is False

    @pytest.mark.asyncio
    async def test_run_seeding_succeeds_when_workspace_creator_binding_was_revoked(self, mock_config_no_admin):
        """Test that a revoked wildcard binding is treated as an operator override."""
        mock_entity_client = MagicMock()
        wildcard_editor = MagicMock()
        wildcard_editor.revoked_at = None
        wildcard_viewer = MagicMock()
        wildcard_viewer.revoked_at = None
        wildcard_creator = MagicMock()
        wildcard_creator.revoked_at = datetime.now(timezone.utc)
        mock_entity_client.get = AsyncMock(side_effect=[wildcard_editor, wildcard_viewer, wildcard_creator])
        mock_entity_client.create = AsyncMock()

        with patch("nhx.core.auth.app.seeding.get_service_config", return_value=mock_config_no_admin):
            result = await run_seeding(mock_entity_client)

        assert result is True
        mock_entity_client.create.assert_not_called()
