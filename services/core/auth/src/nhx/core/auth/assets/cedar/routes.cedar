// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

permit(principal, action == Action::"secretDelegation", resource) when {
    context.verified && context.delegated && !context.serviceId && context.methodLower == "get" &&
    context.pattern == "/apis/secrets/v2/workspaces/{workspace}/secrets/{name}/access" &&
    context.actorCount == 1 && context.actorPerms == ["secrets.access"] &&
    context.subjectCount == 1 && context.subjectPerms == ["secrets.read"]
};

permit(principal, action == Action::"contractGrant", resource) when {
    (!context.actorWitnesses.isEmpty() || (context.secretDelegation && Binding::"delegated".all.containsAll(context.actorPerms))) &&
    (!context.checkSubject || !context.subjectWitnesses.isEmpty())
};

permit(principal, action == Action::"contractGrant", resource) when {
    context.verified && context.workspace != "-" && context.workloadWorkspace == context.workspace &&
    context.imageBuildJob && context.serviceAccount && context.actorBinding.roles.contains("TaskImageBuildRunner") &&
    ((context.method == "GET" && ["revisionList", "taskItem", "buildItem"].contains(context.entityPath)) ||
     (context.method == "PUT" && context.entityPath == "buildById")) && !context.buildWitnesses.isEmpty()
};

permit(principal, action == Action::"route", resource) when {
    ["/health/live", "/health/ready", "/status", "/metrics"].contains(context.path)
};
permit(principal, action == Action::"route", resource) when {
    context.serviceId && !context.delegated && context.pattern == ""
};
// Keep route identity selection in sync across permits and forbids: direct calls
// and delegated branches with actor requirements use actors; otherwise use subjects.
permit(principal, action == Action::"route", resource) when {
    Role::"HelixAdmin".systemMembers.containsAny(if !context.delegated || !context.actorPerms.isEmpty() then context.actors else context.subjects)
};
permit(principal, action == Action::"route", resource) when {
    !(if !context.delegated || !context.actorPerms.isEmpty() then context.actors else context.subjects).isEmpty() && context.hasBranch && (
        (context.actorPerms.isEmpty() && context.subjectPerms.isEmpty()) ||
        (context.workspace == "-" && ["GET", "HEAD"].contains(context.method) &&
            (context.delegated || !context.actorWitnesses.isEmpty())) ||
        (context.contractGrant && (context.workspace != "-" ||
            (!(if !context.delegated || !context.actorPerms.isEmpty() then context.actorServices else context.subjectServices).isEmpty() && ["POST", "PUT", "PATCH", "DELETE"].contains(context.method))))
    )
};

forbid(principal, action == Action::"route", resource) when {
    !context.hasEndpoints && !["/health/live", "/health/ready", "/status", "/metrics", "/cluster-info"].contains(context.path)
};
forbid(principal, action == Action::"route", resource) when { context.pattern != "" && !context.hasBranch };
forbid(principal, action == Action::"route", resource) when { context.deny || Config::"platform".deniedPrefixes.containsAny(context.pathPrefixes) };
forbid(principal, action == Action::"route", resource) when {
    context.delegated && (!context.hasBranch || (if context.workspace == "-" && ["GET", "HEAD"].contains(context.method)
        then context.subjects.isEmpty() || context.actorWitnesses.isEmpty() else !context.contractGrant))
};
forbid(principal, action == Action::"route", resource) when {
    (principal has restricted || context.restrictedOnly) &&
    !(context.callerKind == "service_principal" && context.allowedServices.contains(principal))
};
forbid(principal, action == Action::"route", resource) when {
    !["/health/live", "/health/ready", "/status", "/metrics"].contains(context.path) &&
    !context.requiredScopes.isEmpty() && !context.requiredScopes.containsAny(context.scopes) &&
    (context.requireScope || Config::"platform".scopeFamilies.containsAny(context.families))
};
forbid(principal, action == Action::"route", resource) when {
    context.secretValuePath && context.callerKind != "service_principal" && !context.secretDelegation
};
forbid(principal, action == Action::"route", resource) when {
    context.entitiesNamespace && context.callerKind != "service_principal" &&
    !Role::"HelixAdmin".systemMembers.containsAny(if !context.delegated || !context.actorPerms.isEmpty() then context.actors else context.subjects) &&
    !((context.entityRoute == "workspaceCollection" && ["get", "post"].contains(context.methodLower)) ||
      (context.entityRoute == "workspace" && ["get", "put", "delete"].contains(context.methodLower)) ||
      (context.entityRoute == "workspaceSubresource" && context.entityWorkspace != "-" &&
       ["members", "projects", "entities"].contains(context.subresource) &&
       ["get", "post", "put", "patch", "delete", "head"].contains(context.methodLower)) ||
      (context.entityRoute == "workspaceDeletion" && context.methodLower == "get"))
};
forbid(principal, action == Action::"route", resource) when {
    (context.actorPerms.containsAny(["entities.create", "entities.update", "entities.delete"]) ||
     context.subjectPerms.containsAny(["entities.create", "entities.update", "entities.delete"])) &&
    !(context.targetService == "entities" && context.targetType != "")
};
forbid(principal, action == Action::"route", resource) when {
    ["POST", "PUT", "PATCH", "DELETE"].contains(context.method) && context.targetService == "entities" &&
    Config::"platform".hasTag(context.targetType) && principal != Config::"platform".getTag(context.targetType)
};
forbid(principal, action == Action::"route", resource) when {
    context.callers.contains("service_principal") && !context.callers.contains("principal") &&
    context.callerKind != "service_principal" && !Role::"HelixAdmin".systemMembers.containsAny(if !context.delegated || !context.actorPerms.isEmpty() then context.actors else context.subjects)
};
forbid(principal, action == Action::"route", resource) when {
    context.callers.contains("principal") && !context.callers.contains("service_principal") && context.callerKind == "service_principal"
};
