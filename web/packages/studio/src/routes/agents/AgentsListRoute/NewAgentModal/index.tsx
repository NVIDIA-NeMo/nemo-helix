// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { zodResolver } from '@hookform/resolvers/zod';
import {
  getErrorMessage,
  isBadRequestError,
  isServerError,
} from '@nemo/common/src/api/common/utils';
import { ControlledTextInput } from '@nemo/common/src/components/form/ControlledTextInput';
import { FormModal } from '@nemo/common/src/components/FormModal';
import { WorkspaceModelSelect } from '@nemo/common/src/components/ModelSelectV2/WorkspaceModelSelect';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import type { AgentConfig } from '@nemo/common/src/utils/agents';
import { toValidEntityName } from '@nemo/common/src/utils/entityName';
import { toSentence } from '@nemo/common/src/utils/formatters';
import { hasModelProvider } from '@nemo/common/src/utils/models';
import { Refresh } from '@nemo/icons/icons';
import {
  getAgentsListAgentsQueryKey,
  useAgentsRegisterAgent,
} from '@nemo/sdk/generated/agents/agents';
import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import type { RegisterAgentRequestConfig } from '@nemo/sdk/generated/agents/schema/RegisterAgentRequestConfig';
import {
  Anchor,
  Banner,
  Button,
  Divider,
  Flex,
  FormField,
  Select,
  Stack,
  TabsContent,
  TabsList,
  TabsRoot,
  TabsTrigger,
  Text,
  UploadInputElement,
  UploadRoot,
  UploadTrigger,
} from '@nvidia/foundations-react-core';
import { AgentSource, agentSourceLabels } from '@studio/api/agents/agentSource';
import { AgentSpecFilesetOrphanError } from '@studio/api/agents/agentSpecFileset';
import type { DeploymentPlan } from '@studio/api/agents/deploymentTarget';
import {
  accessHint,
  type RepositoryStorage,
  useCreateAgentFromRepository,
} from '@studio/api/agents/useCreateAgentFromRepository';
import { useCreateAgentFromUpload } from '@studio/api/agents/useCreateAgentFromUpload';
import { useDeployOnCreate } from '@studio/api/agents/useDeployOnCreate';
import { useRepositoryAgents } from '@studio/api/agents/useRepositoryAgents';
import { CodingAgentPromptEditor } from '@studio/components/CodingAgentPromptEditor';
import { DeployOnCreateFields } from '@studio/components/DeployOnCreateFields';
import { TraceFileImportPanel } from '@studio/components/ImportTracesModal/TraceFileImportPanel';
import { TraceImportSkillPrompt } from '@studio/components/ImportTracesModal/TraceImportSkillPrompt';
import { useTraceFileImport } from '@studio/components/ImportTracesModal/useTraceFileImport';
import { DEFAULT_MODEL, PLATFORM_BASE_URL } from '@studio/constants/environment';
import { featureFlags } from '@studio/constants/featureFlags';
import { LINK_GITHUB_NEW_FINE_GRAINED_TOKEN } from '@studio/constants/links';
import { useAgentModelsChatStatus } from '@studio/hooks/useAgentModelsChatStatus';
import { agentIntegrationPrompt } from '@studio/routes/agents/AgentDetailRoute/overview/codingAgentPrompts';
import {
  agentNameSchema,
  isNewAgentTab,
  UPLOAD_AGENT_FORM_DEFAULTS,
  uploadAgentFormSchema,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/const';
import {
  type GitAgentSource,
  formatGitSource,
  gitStorageConfig,
  scpPortHint,
  sshKeySecretDefaults,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/git';
import {
  formatGitHubSource,
  githubStorageConfig,
  githubTokenSecretDefaults,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/github';
import { HostKeyConfirmation } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/HostKeyConfirmation';
import {
  type RepositorySource,
  agentNameFromRepository,
  formatRepositorySource,
  parseRepositorySource,
  withRepositoryPath,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/repository';
import { RepositoryFormatHelp } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/RepositoryFormatHelp';
import {
  ImportTarget,
  TracedAgentTarget,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/TracedAgentTarget';
import type {
  NewAgentModalProps,
  NewAgentTab,
  PickedFile,
  UploadAgentEntry,
  UploadAgentFormData,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/type';
import { useRegisteredAgentNames } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/useRegisteredAgentNames';
import { useSshHostTrust } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/useSshHostTrust';
import { useTraceAgentNames } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/useTraceAgentNames';
import {
  AGENT_CONFIG_RULE,
  agentNameFromConfig,
  bindDefaultModel,
  collectAgentEntries,
  containsDefaultModelPlaceholder,
  DEFAULT_MODEL_PLACEHOLDER,
  DefaultModelRequiredError,
  findNonUtf8Path,
  resolveAgentConfig,
  retryCannotHelp,
  pickedFromDataTransfer,
  pickedFromFileList,
  selectionRootName,
  tooManyPickedFiles,
  totalEntryBytes,
  validateAgentEntries,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/utils';
import { CreateSecretModal } from '@studio/routes/SecretsListRoute/CreateSecretModal';
import { SecretSearchableSelect } from '@studio/routes/SecretsListRoute/SecretSearchableSelect';
import { useQueryClient } from '@tanstack/react-query';
import {
  type ChangeEventHandler,
  type DragEventHandler,
  type FC,
  useCallback,
  useDeferredValue,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { Controller, type SubmitHandler, useForm, useWatch } from 'react-hook-form';

interface RepositoryLookupBase {
  /** The repository the URL names; editing it to name another sets the lookup aside until the field is left. */
  key: string;
  source: RepositorySource;
}

// Select treats an empty value as no selection, so the repository root needs a value of its own.
const ROOT_DIRECTORY_VALUE = '/';

const NO_AGENT_NAMES: readonly string[] = [];

const canonicalAgentName = (name: string): string | undefined => {
  const parsed = agentNameSchema.safeParse(name);
  return parsed.success ? parsed.data : undefined;
};

export const NewAgentModal: FC<NewAgentModalProps> = ({
  open,
  onClose,
  workspace,
  initialName,
  initialTab = 'upload',
}) => {
  const toast = useToast();
  const queryClient = useQueryClient();

  const filesInputRef = useRef<HTMLInputElement>(null);
  const setFolderInput = useCallback((node: HTMLInputElement | null) => {
    // webkitdirectory is absent from React's input attribute types.
    node?.setAttribute('webkitdirectory', '');
  }, []);
  const [entries, setEntries] = useState<UploadAgentEntry[]>([]);
  const [configPath, setConfigPath] = useState('');
  const [sourceLabel, setSourceLabel] = useState('');
  const [selectionError, setSelectionError] = useState<string | undefined>(undefined);
  const [replaceArmedFor, setReplaceArmedFor] = useState<string | null>(null);
  const [tab, setTab] = useState<NewAgentTab>(initialTab);
  const [wasOpen, setWasOpen] = useState(open);
  if (open !== wasOpen) {
    setWasOpen(open);
    if (open) {
      setTab(initialTab);
    }
  }
  const [isSecretModalOpen, setSecretModalOpen] = useState(false);
  const [repoBlurred, setRepoBlurred] = useState(false);
  const [committedSsh, setCommittedSsh] = useState<GitAgentSource | undefined>(undefined);
  const [lookupBase, setLookupBase] = useState<RepositoryLookupBase | null>(null);
  const [tracedAgent, setTracedAgent] = useState('');
  const [uploadNeedsModel, setUploadNeedsModel] = useState(false);
  // Kept so the models it names can be checked before it is registered.
  const [uploadConfig, setUploadConfig] = useState<RegisterAgentRequestConfig | null>(null);
  // Without a lookup, a repository's config is first read by registration, so the need surfaces as its error.
  const [modelRequiredForRepo, setModelRequiredForRepo] = useState<string | null>(null);
  // Set on submit, so an agent created from traces, which has no config to run, is never deployed.
  const deployAfterCreate = useRef<DeploymentPlan | null>(null);
  const deployOnCreate = useDeployOnCreate(workspace, { enabled: open });

  // Stays open while the deployment is requested, so submit shows it is still working.
  const onAgentCreated = async (agent: Agent) => {
    toast.success(`Agent "${agent.name}" created`);
    void queryClient.invalidateQueries({ queryKey: getAgentsListAgentsQueryKey(workspace) });
    if (agent.name) {
      await deployOnCreate.openCreatedAgent(workspace, agent.name, deployAfterCreate.current);
    }
    resetAndClose();
  };

  const {
    mutateAsync: createAgent,
    error: createError,
    isPending: isUploading,
    reset: resetMutation,
  } = useCreateAgentFromUpload({ onSuccess: onAgentCreated });

  const {
    mutateAsync: createAgentFromRepo,
    error: repoError,
    isPending: isImporting,
    reset: resetRepoMutation,
  } = useCreateAgentFromRepository({ onSuccess: onAgentCreated });

  const isPending = isUploading || isImporting;
  const onUploadTab = tab === 'upload';
  const onGitTab = tab === 'git';
  const onTracesTab = tab === 'imported-traces';
  const onCreateTab = onUploadTab || onGitTab || onTracesTab;

  const formDefaults = {
    ...UPLOAD_AGENT_FORM_DEFAULTS,
    name: initialName ?? '',
    defaultModel: DEFAULT_MODEL,
  };
  const {
    control,
    setValue,
    handleSubmit,
    reset: resetForm,
    formState: { errors, isSubmitted, touchedFields },
  } = useForm({
    resolver: zodResolver(uploadAgentFormSchema),
    defaultValues: formDefaults,
    disabled: isPending || deployOnCreate.isDeploying,
    mode: 'onTouched',
  });

  const traceImport = useTraceFileImport({ open, workspace });
  // Fetched on open, not on the tab, so switching to the tab does not reflow the modal.
  const tracedAgents = useTraceAgentNames(workspace, open);
  const hasTracedAgents = tracedAgents.isLoading || tracedAgents.names.length > 0;
  const hasTraceFiles = traceImport.files.length > 0;
  const namedLookup = useRegisteredAgentNames(
    workspace,
    traceImport.namedAgents,
    open && onTracesTab
  );
  const existingNamedAgents = namedLookup.registered;
  const newNamedAgents = traceImport.namedAgents.filter(
    (name) => !existingNamedAgents.includes(name)
  );
  const invalidNamedAgents = newNamedAgents.filter((name) => canonicalAgentName(name) !== name);
  const validNewNamedAgents = newNamedAgents.filter((name) => !invalidNamedAgents.includes(name));
  const [importTarget, setImportTarget] = useState<ImportTarget>(ImportTarget.Existing);
  const [newTracedName, setNewTracedName] = useState('');
  const canonicalNewTracedName = canonicalAgentName(newTracedName.trim());
  const deferredCanonicalName = useDeferredValue(canonicalNewTracedName ?? '');
  const needsTracedName =
    hasTraceFiles &&
    (traceImport.namedAgents.length === 0 ||
      (existingNamedAgents.length > 0
        ? importTarget === ImportTarget.New
        : invalidNamedAgents.length > 0));
  const takenLookup = useRegisteredAgentNames(
    workspace,
    needsTracedName && deferredCanonicalName ? [deferredCanonicalName] : NO_AGENT_NAMES,
    open && onTracesTab
  );
  const newTracedNameError = !needsTracedName
    ? undefined
    : takenLookup.registered.length > 0
      ? `An agent named "${deferredCanonicalName}" already exists.`
      : newTracedName.trim()
        ? agentNameSchema.safeParse(newTracedName.trim()).error?.issues[0]?.message
        : undefined;
  const firstInvalidNamedAgent = invalidNamedAgents[0];
  const suggestedTracedName =
    existingNamedAgents[0] ??
    (firstInvalidNamedAgent === undefined
      ? ''
      : (canonicalAgentName(firstInvalidNamedAgent) ?? ''));
  const [prefilledFor, setPrefilledFor] = useState(suggestedTracedName);
  if (prefilledFor !== suggestedTracedName) {
    setPrefilledFor(suggestedTracedName);
    setNewTracedName(suggestedTracedName);
  }
  const tracedAgentsToRegister =
    needsTracedName && canonicalNewTracedName ? [canonicalNewTracedName] : validNewNamedAgents;
  const invalidNameBlocksAdd =
    existingNamedAgents.length > 0 &&
    invalidNamedAgents.length > 0 &&
    importTarget === ImportTarget.Existing;
  const tracesReady =
    traceImport.canImport &&
    namedLookup.allAnswered &&
    !invalidNameBlocksAdd &&
    (!needsTracedName ||
      (!!canonicalNewTracedName &&
        !newTracedNameError &&
        canonicalNewTracedName === deferredCanonicalName &&
        takenLookup.allAnswered));

  const {
    mutateAsync: createTracedAgent,
    error: tracedCreateError,
    isPending: isCreatingTraced,
    reset: resetTracedMutation,
  } = useAgentsRegisterAgent();

  // useWatch re-renders this modal on every keystroke; the summary depends only on entries.
  const entriesSummary = useMemo(() => {
    if (entries.length === 0) return undefined;
    const size = `${entries.length} ${entries.length === 1 ? 'file' : 'files'}, ${Math.max(1, Math.round(totalEntryBytes(entries) / 1000))} KB`;
    return sourceLabel ? `${sourceLabel} — ${size}` : size;
  }, [sourceLabel, entries]);

  const watchedName = useWatch({ control, name: 'name' });
  const agentPreview = toValidEntityName(watchedName ?? '', '');
  const agentNameError = touchedFields.name || isSubmitted ? errors.name?.message : undefined;
  const watchedRepoUrl = useWatch({ control, name: 'repoUrl' });
  const watchedSecretKey = useWatch({ control, name: 'secretKey' });
  const watchedSshKeySecret = useWatch({ control, name: 'sshKeySecret' });
  const watchedDefaultModel = useWatch({ control, name: 'defaultModel' });
  const [deploymentMode, imageSource, image, registry] = useWatch({
    control,
    name: ['deploymentMode', 'imageSource', 'image', 'registry'],
  });

  // A repository is only a source once it parses; a half-typed URL must not enable submit.
  const parsedRepo = useMemo((): { source?: RepositorySource; problem?: string } => {
    if (!watchedRepoUrl?.trim()) return {};
    try {
      return { source: parseRepositorySource(watchedRepoUrl) };
    } catch (error) {
      return { problem: getErrorMessage(error as Error) };
    }
  }, [watchedRepoUrl]);
  const repoSource = parsedRepo.source;
  const repoKey = repoSource ? formatRepositorySource(repoSource) : null;
  // Held back until the field is left, so the message is not a running commentary on typing.
  const repoFieldError = errors.repoUrl?.message ?? (repoBlurred ? parsedRepo.problem : undefined);
  const isSsh = repoSource?.kind === 'ssh';
  const secretField = isSsh ? 'sshKeySecret' : 'secretKey';
  const portHint = isSsh ? scpPortHint(watchedRepoUrl ?? '') : undefined;
  const liveSsh = repoSource?.kind === 'ssh' ? repoSource.source : undefined;
  const sshCommitted = Boolean(
    committedSsh && liveSsh && committedSsh.url === liveSsh.url && committedSsh.ref === liveSsh.ref
  );
  const hostTrust = useSshHostTrust(workspace, open ? committedSsh?.url : undefined);
  const knownHosts = sshCommitted ? hostTrust.knownHosts : '';

  // Choosing a directory rewrites the URL, so the lookup stays on the base it was made for.
  const lookupSource = lookupBase && lookupBase.key === repoKey ? lookupBase.source : undefined;
  const lookupStorage = ((): RepositoryStorage | undefined => {
    if (!open || !onGitTab || !lookupSource) {
      return undefined;
    }
    if (lookupSource.kind === 'github') {
      return githubStorageConfig(lookupSource.source, watchedSecretKey?.trim() || undefined);
    }
    // An SSH repository can only be read once its key is chosen and its host trusted.
    return watchedSshKeySecret && knownHosts
      ? gitStorageConfig(lookupSource.source, watchedSshKeySecret, knownHosts)
      : undefined;
  })();
  const repositoryAgents = useRepositoryAgents(workspace, lookupStorage);
  const lookup = lookupStorage ? repositoryAgents.data : undefined;
  const lookupError = lookupStorage ? repositoryAgents.error : null;
  const basePath = lookupSource?.source.path ?? '';
  const agentDirectories = (lookup?.directories ?? []).map((directory) => ({
    ...directory,
    repositoryPath: [basePath, directory.path].filter(Boolean).join('/'),
  }));
  const chosenDirectory = agentDirectories.find(
    (directory) => directory.repositoryPath === (repoSource?.source.path ?? '')
  );
  const lookupIsComplete = lookup !== undefined && lookup.unchecked.length === 0;
  const pathHasNoAgent = lookupIsComplete && !chosenDirectory;
  const chosenNeedsModel = chosenDirectory
    ? containsDefaultModelPlaceholder(chosenDirectory.config)
    : false;

  const lookupLabel = lookupSource ? formatRepositorySource(lookupSource) : '';
  const lookupProblem = ((): string | undefined => {
    if (lookupError) {
      const reason = getErrorMessage(lookupError).replace(/\.+$/, '');
      const hint =
        isBadRequestError(lookupError) && lookupStorage ? ` ${accessHint(lookupStorage)}` : '';
      return `Could not look for agents in ${lookupLabel}: ${reason}.${hint}`;
    }
    if (lookup && agentDirectories.length === 0) {
      return `No agent config found in ${lookupLabel}. ${AGENT_CONFIG_RULE}`;
    }
    return undefined;
  })();
  const lookupNotes = [
    ...(lookup?.problems ?? []),
    ...(lookup && lookup.unchecked.length > 0
      ? [
          `Some directories were not checked${lookupSource?.kind === 'github' ? ", to stay within GitHub's request limits" : ''}. If the agent is not listed, add its directory to the repository URL after #.`,
        ]
      : []),
  ];
  const lookupStatus = ((): string | undefined => {
    if (repositoryAgents.isFetching) {
      return 'Looking for agents in the repository…';
    }
    if (!lookupProblem && lookup && !chosenDirectory) {
      return 'Choose the agent to register.';
    }
    return undefined;
  })();
  const lookupMessage = [lookupProblem ?? lookupStatus, ...lookupNotes].filter(Boolean).join(' ');
  const canRetryLookup = lookupError !== null && !retryCannotHelp(lookupError);

  // With a platform default to preselect, the picker shows up front even before the agent config is known.
  const needsModel = onGitTab
    ? repoKey !== null &&
      (Boolean(DEFAULT_MODEL) || chosenNeedsModel || modelRequiredForRepo === repoKey)
    : uploadNeedsModel;

  const hostUntrusted = isSsh && !knownHosts;
  const repoReady = Boolean(repoSource && (!isSsh || (watchedSshKeySecret && knownHosts)));
  // Derived, not stored: an armed replace targets one fileset, so editing the name
  // disarms it in the same render rather than one render later.
  const replaceOrphan = replaceArmedFor !== null && replaceArmedFor === agentPreview;

  const resetAndClose = () => {
    resetMutation();
    resetRepoMutation();
    resetTracedMutation();
    resetForm(formDefaults);
    deployAfterCreate.current = null;
    setEntries([]);
    setSourceLabel('');
    setSelectionError(undefined);
    setReplaceArmedFor(null);
    setRepoBlurred(false);
    hostTrust.reset();
    setCommittedSsh(undefined);
    setLookupBase(null);
    setTracedAgent('');
    traceImport.reset();
    setImportTarget(ImportTarget.Existing);
    setNewTracedName('');
    setUploadNeedsModel(false);
    setUploadConfig(null);
    setModelRequiredForRepo(null);
    onClose();
  };

  // Selection reads finish out of order, so the newest selection has to win.
  const selectionSeq = useRef(0);
  const beginSelection = (): (() => boolean) => {
    const selection = ++selectionSeq.current;
    // Dropping the entries disables submit until this selection validates.
    resetMutation();
    resetRepoMutation();
    setEntries([]);
    setSelectionError(undefined);
    setReplaceArmedFor(null);
    setUploadNeedsModel(false);
    setUploadConfig(null);
    return () => selection !== selectionSeq.current;
  };

  // Picks, drops and repositories all land here so every source is validated the same way.
  const acceptEntries = async (
    collected: UploadAgentEntry[],
    label: string,
    superseded: () => boolean
  ) => {
    setSourceLabel(label);

    const problem = validateAgentEntries(collected);
    if (problem) {
      setEntries([]);
      setSelectionError(problem);
      return;
    }

    const binaryPath = await findNonUtf8Path(collected);
    if (superseded()) return;
    if (binaryPath) {
      setEntries([]);
      setSelectionError(
        `${binaryPath} is not a text file. Agent files are delivered to container deployments as text, so the agent would fail to deploy. Remove it and try again.`
      );
      return;
    }

    const resolution = await resolveAgentConfig(collected);
    if (superseded()) return;
    if (!resolution.ok) {
      setEntries([]);
      setSelectionError(resolution.error);
      return;
    }

    setValue('name', initialName ?? agentNameFromConfig(resolution.config) ?? '', {
      shouldValidate: true,
    });
    setUploadNeedsModel(containsDefaultModelPlaceholder(resolution.config));
    setUploadConfig(resolution.config);
    setConfigPath(resolution.path);
    setEntries(collected);
  };

  const acceptPicked = (picked: PickedFile[], superseded: () => boolean) =>
    acceptEntries(collectAgentEntries(picked), selectionRootName(picked), superseded);

  const onRepoUrlBlur = () => {
    setRepoBlurred(true);
    setCommittedSsh(repoSource?.kind === 'ssh' ? repoSource.source : undefined);
    if (!repoSource || !repoKey) {
      return;
    }
    if (lookupBase?.key !== repoKey) {
      setLookupBase({ key: repoKey, source: repoSource });
    }
    if (!watchedName?.trim()) {
      setValue('name', agentNameFromRepository(repoSource), { shouldValidate: true });
    }
  };

  const chooseAgentPath = (value: string) => {
    if (!repoSource) {
      return;
    }
    const chosen = withRepositoryPath(repoSource, value === ROOT_DIRECTORY_VALUE ? '' : value);
    const name = watchedName?.trim();
    if (!name || name === agentNameFromRepository(repoSource)) {
      setValue('name', agentNameFromRepository(chosen), { shouldValidate: true });
    }
    const key = formatRepositorySource(chosen);
    setValue('repoUrl', key, { shouldValidate: true });
    setLookupBase((base) => (base ? { ...base, key } : base));
    resetRepoMutation();
  };

  const rejectOversized = (count: number): boolean => {
    const oversized = tooManyPickedFiles(count);
    if (!oversized) return false;
    setEntries([]);
    setSourceLabel('');
    setSelectionError(oversized);
    return true;
  };

  const onFilesPicked: ChangeEventHandler<HTMLInputElement> = async (event) => {
    const fileList = event.target.files;
    const pickedCount = fileList?.length ?? 0;
    if (pickedCount === 0) return;

    const superseded = beginSelection();
    if (rejectOversized(pickedCount)) {
      event.target.value = '';
      return;
    }

    const picked = pickedFromFileList(Array.from(fileList ?? []));
    event.target.value = '';
    await acceptPicked(picked, superseded);
  };

  const onFilesDropped: DragEventHandler<HTMLLabelElement> = async (event) => {
    event.preventDefault();
    event.stopPropagation();
    if (isPending) return;

    const items = Array.from(event.dataTransfer.items);
    if (items.length === 0) return;

    const superseded = beginSelection();
    const picked = await pickedFromDataTransfer(items);
    if (superseded()) return;

    if (picked.length === 0) {
      setSelectionError('That drop contained no readable files.');
      return;
    }
    if (rejectOversized(picked.length)) return;

    await acceptPicked(picked, superseded);
  };

  // Keyed on the active tab: the fileset has one source, and it is the one the user can see.
  const onSubmit: SubmitHandler<UploadAgentFormData> = async (formData) => {
    const name = formData.name.trim();
    // A choice made for another source must never bind silently into this one.
    const defaultModel = needsModel ? formData.defaultModel || undefined : undefined;
    deployAfterCreate.current = deployOnCreate.plan(formData);
    try {
      if (onGitTab) {
        if (!repoSource || !repoReady) {
          return;
        }
        const { storage, sourceLabel } =
          repoSource.kind === 'ssh'
            ? {
                storage: gitStorageConfig(repoSource.source, formData.sshKeySecret, knownHosts),
                sourceLabel: formatGitSource(repoSource.source),
              }
            : {
                storage: githubStorageConfig(
                  repoSource.source,
                  formData.secretKey?.trim() || undefined
                ),
                sourceLabel: formatGitHubSource(repoSource.source),
              };
        await createAgentFromRepo({
          workspace,
          name,
          storage,
          sourceLabel,
          configPath: chosenDirectory?.configFile,
          defaultModel,
          replaceOrphanedFileset: replaceOrphan,
        });
        return;
      }
      await createAgent({
        workspace,
        name,
        entries,
        configPath,
        defaultModel,
        replaceOrphanedFileset: replaceOrphan,
      });
    } catch (error) {
      // An orphaned fileset is recoverable, so the next submit replaces it.
      setReplaceArmedFor(error instanceof AgentSpecFilesetOrphanError ? name : null);
      if (error instanceof DefaultModelRequiredError && onGitTab) {
        setModelRequiredForRepo(repoKey);
      }
    }
  };

  // An agent seen only in telemetry has no config to register, and the platform defaults an
  // empty one to nat-workflow-v1. It exists so its traces, evaluations and insights attach to a
  // real agent; deploying or chatting with it still needs a config.
  const registerTracedAgents = async (names: readonly string[]) => {
    deployAfterCreate.current = null;
    const registered: Agent[] = [];
    const failed: string[] = [];
    for (const name of names) {
      try {
        registered.push(
          await createTracedAgent({
            workspace,
            data: { name, config: {}, labels: agentSourceLabels(AgentSource.Traces) },
          })
        );
      } catch {
        failed.push(name);
      }
    }
    const [first, ...others] = registered;
    if (!first) {
      return;
    }
    if (others.length > 0) {
      toast.success(`Also registered ${others.map(({ name }) => `"${name}"`).join(', ')}.`);
    }
    if (failed.length > 0) {
      toast.error(
        `Could not register ${failed.map((name) => `"${name}"`).join(', ')}; their traces were imported.`
      );
    }
    await onAgentCreated(first);
  };

  const registerFromTraceFiles = async () => {
    const override = needsTracedName ? canonicalNewTracedName : undefined;
    const outcome = await traceImport.runImport(override ? { agent: override } : undefined);
    if (!outcome || outcome.succeeded === 0) {
      return;
    }
    const toRegister = override
      ? [override]
      : tracedAgentsToRegister.filter((name) => outcome.agents.includes(name));
    if (toRegister.length > 0) {
      await registerTracedAgents(toRegister);
      return;
    }
    const [existing] = existingNamedAgents;
    if (!existing) {
      return;
    }
    await deployOnCreate.openCreatedAgent(workspace, existing, null);
    resetAndClose();
  };

  const registerFromTraces = async () => {
    resetTracedMutation();
    if (hasTraceFiles) {
      await registerFromTraceFiles();
      return;
    }
    if (tracedAgent) {
      await registerTracedAgents([tracedAgent]);
    }
  };

  // No fallback argument: getErrorMessage prefers one over a plain Error's own message.
  const failure = onGitTab
    ? repoError
    : onTracesTab
      ? tracedCreateError
      : (selectionError ?? createError);
  const errorMessage =
    typeof failure === 'string'
      ? failure
      : failure
        ? getErrorMessage(failure) || 'Failed to create agent'
        : undefined;

  const canRetryRepository =
    isServerError(repoError) || (repoError instanceof Error && isServerError(repoError.cause));

  const errorBannerRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (errorMessage) {
      errorBannerRef.current?.scrollIntoView?.({ block: 'nearest' });
    }
  }, [errorMessage]);

  const busy = isPending || isCreatingTraced || deployOnCreate.isDeploying;
  const awaitingDeployModes = deployOnCreate.blocksSubmit({
    deploymentMode,
    imageSource,
    image,
    registry,
  });
  const awaitingModel = needsModel && !watchedDefaultModel;

  // A warning, never a block: the model may be created, or its provider recovered, after registering.
  // Gated on open: a file read that settles after closing must not start lookups behind it.
  const pickedModel =
    open && (onUploadTab || onGitTab) && needsModel ? watchedDefaultModel || undefined : undefined;
  // A repository's config is known only once its lookup has found the chosen directory.
  const knownConfig = onUploadTab ? uploadConfig : onGitTab ? chosenDirectory?.config : undefined;
  const configToCheck = useMemo((): AgentConfig | undefined => {
    if (!open || !knownConfig) {
      return undefined;
    }
    if (!containsDefaultModelPlaceholder(knownConfig)) {
      return knownConfig as AgentConfig;
    }
    return pickedModel ? (bindDefaultModel(knownConfig, pickedModel) as AgentConfig) : undefined;
  }, [open, knownConfig, pickedModel]);
  const modelsStatus = useAgentModelsChatStatus(configToCheck, pickedModel ? [pickedModel] : []);
  const modelWarning =
    modelsStatus.status === 'disabled'
      ? `${toSentence(modelsStatus.reason ?? 'A model this agent uses is unavailable.')} The agent will fail until it is available, but you can still register it.`
      : modelsStatus.status === 'pending'
        ? "The provider serving this agent's model is still starting. The agent will fail until it is ready, but you can still register it."
        : undefined;

  const defaultModelField = needsModel ? (
    <Controller
      control={control}
      name="defaultModel"
      render={({ field }) => (
        <FormField
          slotLabel="Model"
          slotHelp={
            DEFAULT_MODEL
              ? `Used wherever the agent config sets a model to ${DEFAULT_MODEL_PLACEHOLDER}. Starts as the platform's default model.`
              : 'No default model is selected. Choose the model this agent will use.'
          }
        >
          <WorkspaceModelSelect
            workspace={workspace}
            include={hasModelProvider}
            value={field.value ? { model: field.value } : null}
            onValueChange={({ model }) => field.onChange(model)}
            placeholder="Select a model"
            disabled={field.disabled || (onGitTab && hostUntrusted)}
            hideAdapters
            fullWidth
            aria-label="Model"
          />
        </FormField>
      )}
    />
  ) : null;

  const deployFields = <DeployOnCreateFields deployOnCreate={deployOnCreate} control={control} />;

  return (
    <>
      <FormModal
        open={open}
        onClose={resetAndClose}
        className="w-[800px] max-w-[90vw]"
        title="Register an agent with NeMo Helix"
        submitButtonText={
          replaceOrphan
            ? 'Replace and register'
            : onTracesTab &&
                hasTraceFiles &&
                !needsTracedName &&
                tracedAgentsToRegister.length === 0
              ? 'Import traces'
              : 'Register'
        }
        onSubmit={(event) => {
          // The traced-agent choice is not part of the upload form, so it submits on its own
          // rather than through a resolver that would reject the empty name field.
          if (onTracesTab) {
            event.preventDefault();
            void registerFromTraces();
            return;
          }
          handleSubmit(onSubmit)(event);
        }}
        disabled={busy || traceImport.isImporting}
        loading={busy || traceImport.isImporting}
        submitDisabled={
          onGitTab
            ? !repoReady || pathHasNoAgent || awaitingDeployModes || awaitingModel
            : onTracesTab
              ? hasTraceFiles
                ? !tracesReady
                : !tracedAgent
              : entries.length === 0 || awaitingDeployModes || awaitingModel
        }
        slotFooterRight={
          onCreateTab ? undefined : (
            <Button color="brand" type="button" onClick={resetAndClose}>
              Close
            </Button>
          )
        }
      >
        <TabsRoot
          value={tab}
          onValueChange={(value) => {
            if (isNewAgentTab(value) && !traceImport.isImporting) {
              setTab(value);
            }
          }}
        >
          <TabsList aria-label="Ways to register an agent">
            <TabsTrigger value="upload" disabled={traceImport.isImporting}>
              Register with code upload
            </TabsTrigger>
            <TabsTrigger value="git" disabled={traceImport.isImporting}>
              {featureFlags.gitAgentsEnabled ? 'Register from Git' : 'Register from GitHub'}
            </TabsTrigger>
            <TabsTrigger value="imported-traces" disabled={traceImport.isImporting}>
              Register from traces
            </TabsTrigger>
            <TabsTrigger value="coding-agent-prompt" disabled={traceImport.isImporting}>
              Coding agent prompt
            </TabsTrigger>
          </TabsList>

          <TabsContent value="upload" className="items-stretch p-0 pt-density-lg">
            <Stack gap="density-md">
              <FormField slotLabel="Select agent config files" labelable={false}>
                <UploadRoot multiple disabled={isPending}>
                  <UploadTrigger
                    className="w-full"
                    data-testid="agent-directory-dropzone"
                    onDrop={onFilesDropped}
                    slotAnchor={sourceLabel ? 'Choose a different folder' : 'Choose a folder'}
                    slotHeaderText=" containing an agent config, or drop it here."
                  >
                    <UploadInputElement
                      ref={setFolderInput}
                      data-testid="agent-directory-input"
                      multiple
                      onChange={onFilesPicked}
                    />
                  </UploadTrigger>
                </UploadRoot>
              </FormField>
              <Flex justify={entriesSummary ? 'between' : 'end'} align="center">
                {entriesSummary ? <Text kind="body/regular/sm">{entriesSummary}</Text> : null}
                {/* A native picker offers files or directories, never both, so the file pick is its own control. */}
                <Button
                  kind="tertiary"
                  size="small"
                  type="button"
                  disabled={isPending}
                  onClick={() => filesInputRef.current?.click()}
                >
                  Choose files instead
                </Button>
                <input
                  ref={filesInputRef}
                  data-testid="agent-files-input"
                  type="file"
                  multiple
                  className="hidden"
                  onChange={onFilesPicked}
                />
              </Flex>
              <ControlledTextInput
                useControllerProps={{ control, name: 'name' }}
                label="Name"
                formFieldProps={{
                  slotHelp: agentNameError ? undefined : agentPreview ? (
                    <>
                      Your agent will be created as{' '}
                      <span className="text-primary">{agentPreview}</span>
                    </>
                  ) : undefined,
                  slotError: agentNameError,
                  status: agentNameError ? 'error' : undefined,
                }}
              />
              {defaultModelField}
              {deployFields}
            </Stack>
          </TabsContent>

          <TabsContent value="git" className="items-stretch p-0 pt-density-lg">
            <Stack gap="density-md">
              <ControlledTextInput
                label="Repository URL"
                placeholder={
                  featureFlags.gitAgentsEnabled
                    ? 'github.com/owner/repo or git@host:org/repo.git'
                    : 'github.com/owner/repo'
                }
                disabled={isPending}
                useControllerProps={{ control, name: 'repoUrl' }}
                formFieldProps={{
                  slotInfo: <RepositoryFormatHelp />,
                  slotHelp: portHint
                    ? `${portHint.port} is read as part of the path, so Studio connects on port 22. To use port ${portHint.port}, enter ${portHint.sshUrl}`
                    : undefined,
                  slotError: repoFieldError,
                  // FormField drops slotError unless the field is also marked failed.
                  status: repoFieldError ? 'error' : undefined,
                }}
                attributes={{ Input: { onBlur: onRepoUrlBlur } }}
              />
              {isSsh && sshCommitted ? (
                <HostKeyConfirmation
                  hostKeys={hostTrust.hostKeys}
                  settled={hostTrust.settled}
                  trusted={hostTrust.trusted}
                  onTrustedChange={hostTrust.setTrusted}
                  host={hostTrust.host}
                  disabled={isPending}
                />
              ) : null}
              <SecretSearchableSelect
                key={secretField}
                workspace={workspace}
                queryEnabled={open && onGitTab && Boolean(workspace)}
                ensureOptionValue={(isSsh ? watchedSshKeySecret : watchedSecretKey) || undefined}
                useControllerProps={{ control, name: secretField }}
                onRequestNewSecret={() => setSecretModalOpen(true)}
                triggerPlaceholder=""
                disabled={isPending}
                formFieldProps={{
                  slotLabel: isSsh ? 'SSH private key' : 'Access token secret',
                  slotHelp: isSsh
                    ? 'A workspace secret holding an unencrypted private key that can read the repository, such as a deploy key.'
                    : undefined,
                  slotInfo: isSsh
                    ? undefined
                    : "Needed only for a private repository: a workspace secret holding a GitHub personal access token that can read the repository's contents. Choose New Secret to store one.",
                  slotError: errors[secretField]?.message,
                }}
              />
              {lookupStorage ? (
                <FormField
                  slotLabel="Agent directory"
                  labelable={false}
                  slotHelp={lookupProblem ? undefined : lookupMessage || undefined}
                  slotError={lookupProblem ? lookupMessage : undefined}
                  status={lookupProblem ? 'error' : undefined}
                >
                  <Flex align="center" gap="density-sm" className="w-full">
                    <Select
                      aria-label="Agent directory"
                      className="flex-1"
                      value={
                        chosenDirectory
                          ? chosenDirectory.repositoryPath || ROOT_DIRECTORY_VALUE
                          : ''
                      }
                      onValueChange={chooseAgentPath}
                      disabled={isPending || agentDirectories.length === 0}
                      placeholder={
                        repositoryAgents.isFetching ? 'Looking for agents…' : 'Select an agent'
                      }
                      items={agentDirectories.map(({ repositoryPath }) => ({
                        value: repositoryPath || ROOT_DIRECTORY_VALUE,
                        children: repositoryPath || 'Repository root',
                      }))}
                    />
                    {canRetryLookup ? (
                      <Button
                        kind="secondary"
                        size="small"
                        type="button"
                        disabled={isPending}
                        onClick={() => void repositoryAgents.refetch()}
                      >
                        <Refresh size="14" aria-hidden />
                        Retry
                      </Button>
                    ) : null}
                  </Flex>
                </FormField>
              ) : null}
              <ControlledTextInput
                useControllerProps={{ control, name: 'name' }}
                label="Name"
                disabled={isPending || hostUntrusted}
                formFieldProps={{
                  slotHelp: agentNameError ? undefined : agentPreview ? (
                    <>
                      Your agent will be created as{' '}
                      <span className="text-primary">{agentPreview}</span>
                    </>
                  ) : undefined,
                  slotError: agentNameError,
                  status: agentNameError ? 'error' : undefined,
                }}
              />
              {defaultModelField}
              {deployFields}
            </Stack>
          </TabsContent>

          <TabsContent value="imported-traces" className="items-stretch p-0 pt-density-lg">
            <Stack gap="density-2xl">
              <TraceFileImportPanel
                traceImport={traceImport}
                description={
                  <Text kind="body/regular/sm" color="subtle">
                    Register an agent from its traces. Add exported runs as ATIF trajectories,
                    OpenTelemetry spans (JSON, JSONL or protobuf) or captured chat completions, and
                    Register imports them and registers the agent they name.
                    {hasTracedAgents && !hasTraceFiles
                      ? ` Or pick an agent that has already sent traces to workspace ${workspace}.`
                      : null}
                  </Text>
                }
              />
              {hasTraceFiles ? (
                <TracedAgentTarget
                  existingAgents={existingNamedAgents}
                  newAgents={validNewNamedAgents}
                  invalidAgents={invalidNamedAgents}
                  includesUnattributable={traceImport.includesUnattributable}
                  canonicalName={canonicalNewTracedName}
                  target={importTarget}
                  onTargetChange={setImportTarget}
                  newName={newTracedName}
                  onNewNameChange={setNewTracedName}
                  newNameError={newTracedNameError}
                  disabled={traceImport.isImporting || busy}
                />
              ) : null}
              <TraceImportSkillPrompt
                workspace={workspace}
                title="Or have a coding agent import them with a skill"
                collapsible
              />
              {hasTracedAgents && !hasTraceFiles ? (
                <>
                  <Flex align="center" gap="density-md">
                    <Divider className="flex-1" />
                    <Text kind="label/semibold/sm" className="text-secondary">
                      OR
                    </Text>
                    <Divider className="flex-1" />
                  </Flex>
                  <FormField slotLabel="Choose an unregistered agent from ingested traces">
                    <Select
                      value={tracedAgent}
                      onValueChange={(value) => {
                        resetTracedMutation();
                        setTracedAgent(value);
                      }}
                      disabled={
                        isCreatingTraced || tracedAgents.isLoading || traceImport.isImporting
                      }
                      placeholder={tracedAgents.isLoading ? 'Loading...' : 'Select an agent'}
                      items={tracedAgents.names.map((name) => ({ value: name, children: name }))}
                    />
                  </FormField>
                </>
              ) : null}
            </Stack>
          </TabsContent>

          <TabsContent value="coding-agent-prompt" className="items-stretch p-0 pt-density-lg">
            <CodingAgentPromptEditor
              prompt={agentIntegrationPrompt({ workspace, baseUrl: PLATFORM_BASE_URL })}
            />
          </TabsContent>
        </TabsRoot>
        {(onUploadTab || onGitTab) && modelWarning && (
          <Banner kind="inline" status="warning" data-testid="agent-model-warning">
            {modelWarning}
          </Banner>
        )}
        {onCreateTab && errorMessage && (
          <Banner
            ref={errorBannerRef}
            kind="inline"
            status="error"
            slotActions={
              onGitTab && canRetryRepository ? (
                <Button
                  kind="secondary"
                  size="small"
                  type="button"
                  disabled={busy}
                  onClick={() => void handleSubmit(onSubmit)()}
                >
                  <Refresh size="14" aria-hidden />
                  Retry
                </Button>
              ) : undefined
            }
          >
            {errorMessage}
          </Banner>
        )}
      </FormModal>
      {isSecretModalOpen ? (
        <CreateSecretModal
          workspace={workspace}
          instruction={
            isSsh
              ? 'Paste an unencrypted SSH private key that can read the repository, such as a deploy key, including its BEGIN and END lines.'
              : 'Store a GitHub personal access token so NeMo Helix can read the repository. A fine-grained token limited to that repository, with Contents set to read-only, is enough.'
          }
          initialValues={
            repoSource?.kind === 'ssh'
              ? sshKeySecretDefaults(repoSource.source)
              : githubTokenSecretDefaults(repoSource?.source)
          }
          multilineValue={isSsh}
          valueHelp={
            isSsh ? undefined : (
              <Anchor
                href={LINK_GITHUB_NEW_FINE_GRAINED_TOKEN}
                target="_blank"
                rel="noopener noreferrer"
              >
                Create a token on GitHub
              </Anchor>
            )
          }
          open
          onClose={() => setSecretModalOpen(false)}
          onSecretCreated={(secretName) => {
            setValue(secretField, secretName, { shouldValidate: true });
            setSecretModalOpen(false);
          }}
        />
      ) : null}
    </>
  );
};
