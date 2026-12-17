// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// A Binding contains the bounded role closure for ONE identity in ONE workspace.
// A restricted service always uses its assigned role; other services default to
// ServiceSystem only when no direct role exists in this workspace.
permit(principal, action == Action::"role", resource) when {
    (if context.serviceId && principal has restricted then principal.restricted
     else if context.serviceId && resource.roles.isEmpty() then Binding::"service"
     else resource).roles.contains(context.role)
};

permit(principal, action == Action::"permission", resource) when {
    context.wellFormed &&
    (if context.serviceId && principal has restricted then principal.restricted
     else if context.serviceId && resource.roles.isEmpty() then Binding::"service"
     else resource).ordinary.containsAny(["*", context.permission])
};

// A service-only inherited grant belongs to the actual service caller, not an
// alias, group or represented service. Other inherited grants remain ordinary.
permit(principal, action == Action::"permission", resource) when {
    context.wellFormed && context.serviceId && principal == context.actor &&
    context.callerKind == "service_principal" && (context.actorSide || !context.delegated) &&
    (if principal has restricted then principal.restricted
     else if resource.roles.isEmpty() then Binding::"service" else resource)
    .service.containsAny(["*", context.permission])
};

permit(principal, action == Action::"permission", resource) when {
    context.wellFormed && !context.qualified && context.public.ordinary.containsAny(["*", context.permission])
};

// A service-shaped group on a direct wildcard GET/HEAD is not the caller.
// Only this group's explicit system binding can contribute ordinary permissions.
permit(principal, action == Action::"groupPermission", resource) when {
    !resource.roles.isEmpty() && resource.ordinary.containsAny(["*", context.permission])
};

// The adapter supplies only the permission results for THIS candidate identity.
permit(principal, action == Action::"covers", resource) when {
    context.granted.containsAll(context.required) || Role::"HelixAdmin".systemMembers.contains(principal)
};

permit(principal, action == Action::"query", resource) when {
    (!context.explicit || !context.actors.isEmpty()) && (!context.checkActor || !context.actorWitnesses.isEmpty()) &&
    (!context.checkSubject || !context.subjectWitnesses.isEmpty())
};

permit(principal, action == Action::"membership", resource) when { !context.witnesses.isEmpty() };

// Classify one authoritative workspace's *direct* grants. A wildcard is public
// even if it also has a system role. This internal action does not authorize its
// caller to read a workspace and is not a public /authz entrypoint.
permit(principal, action == Action::"inspectWorkspaceGrantBoundary", resource) when {
    !context.nonServiceGrantees.contains(Identity::"*") &&
    Role::"HelixAdmin".systemMembers.containsAll(context.nonServiceGrantees)
};
