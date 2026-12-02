// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { zodResolver } from '@hookform/resolvers/zod';
import { getErrorMessage, isBadRequestError } from '@nemo/common/src/api/common/utils';
import { ControlledTextInput } from '@nemo/common/src/components/form/ControlledTextInput';
import { FormModal } from '@nemo/common/src/components/FormModal';
import { WorkspaceModelSelect } from '@nemo/common/src/components/ModelSelectV2/WorkspaceModelSelect';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { toValidEntityName } from '@nemo/common/src/utils/entityName';
import { hasModelProvider } from '@nemo/common/src/utils/models';
import { Refresh } from '@nemo/icons/icons';
import {
  getAgentsListAgentsQueryKey,
  useAgentsRegisterAgent,
} from '@nemo/sdk/generated/agents/agents';
import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import {
  Anchor,
  Banner,
  Button,
  Flex,
  FormField,
  Label,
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
import { AgentSpecFilesetOrphanError } from '@studio/api/agents/agentSpecFileset';
import {
  accessHint,
  AgentConfigNotFoundError,
  useCreateAgentFromRepository,
} from '@studio/api/agents/useCreateAgentFromRepository';
import { useCreateAgentFromUpload } from '@studio/api/agents/useCreateAgentFromUpload';
import { type DeployOnCreatePlan, useDeployOnCreate } from '@studio/api/agents/useDeployOnCreate';
import {
  type GitAgentLookup,
  useGitAgentDirectories,
} from '@studio/api/files/useGitAgentDirectories';
import { CodingAgentPromptEditor } from '@studio/components/CodingAgentPromptEditor';
import { DeployOnCreateFields } from '@studio/components/DeployOnCreateFields';
import { DEFAULT_MODEL, PLATFORM_BASE_URL } from '@studio/constants/environment';
import { LINK_GITHUB_NEW_FINE_GRAINED_TOKEN } from '@studio/constants/links';
import { agentIntegrationPrompt } from '@studio/routes/agents/AgentDetailRoute/overview/codingAgentPrompts';
import {
  AGENT_CONFIG_FILENAME,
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
import type {
  NewAgentModalProps,
  NewAgentTab,
  PickedFile,
  UploadAgentEntry,
  UploadAgentFormData,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/type';
import { useSshHostTrust } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/useSshHostTrust';
import { useTraceAgentNames } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/useTraceAgentNames';
import {
  agentNameFromConfig,
  collectAgentEntries,
  containsDefaultModelPlaceholder,
  DEFAULT_MODEL_PLACEHOLDER,
  DefaultModelRequiredError,
  findNonUtf8Path,
  resolveAgentConfig,
  pickedFromDataTransfer,
  pickedFromFileList,
  retryCannotHelp,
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
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { Controller, type SubmitHandler, useForm, useWatch } from 'react-hook-form';

// Select values cannot be empty, so the repository root needs a stand-in.
const ROOT_AGENT_PATH = '.';

interface DiscoveredAgents {
  repository: string;
  paths: readonly string[];
}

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
  const [discoveredAgents, setDiscoveredAgents] = useState<DiscoveredAgents | null>(null);
  const [tracedAgent, setTracedAgent] = useState('');
  const [uploadNeedsModel, setUploadNeedsModel] = useState(false);
  // A repository's agent.yaml is only read during registration, so the need surfaces as that attempt's error.
  const [modelRequiredForRepo, setModelRequiredForRepo] = useState<string | null>(null);
  // Set on submit, so an agent created from traces, which has no config to run, is never deployed.
  const deployAfterCreate = useRef<DeployOnCreatePlan | null>(null);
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

  const tracedAgents = useTraceAgentNames(workspace, open && tab === 'imported-traces');

  const {
    mutateAsync: createTracedAgent,
    error: tracedCreateError,
    isPending: isCreatingTraced,
    reset: resetTracedMutation,
  } = useAgentsRegisterAgent({ mutation: { onSuccess: onAgentCreated } });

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
  const watchedDeploy = useWatch({ control, name: 'deploy' });
  const watchedDefaultModel = useWatch({ control, name: 'defaultModel' });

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
  // With a platform default to preselect, the picker shows up front: agent.yaml is only read on submit.
  const needsModel = onGitTab
    ? repoKey !== null && (Boolean(DEFAULT_MODEL) || modelRequiredForRepo === repoKey)
    : uploadNeedsModel;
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

  const agentLookup: GitAgentLookup | undefined =
    open && committedSsh && watchedSshKeySecret && knownHosts
      ? {
          url: committedSsh.url,
          ref: committedSsh.ref,
          sshKeySecret: watchedSshKeySecret,
          knownHosts,
        }
      : undefined;
  const { search: agentSearch, settled: agentSearchSettled } = useGitAgentDirectories(
    workspace,
    agentLookup
  );
  const searchingAgents =
    isSsh && Boolean(watchedSshKeySecret && knownHosts) && !agentSearchSettled;
  const foundAgentPaths =
    isSsh && agentSearchSettled && agentSearch.isSuccess ? agentSearch.data : undefined;
  const agentSearchError =
    isSsh && agentSearchSettled && agentSearch.isError ? agentSearch.error : null;
  const repositoryWithoutPath = repoSource
    ? formatRepositorySource(withRepositoryPath(repoSource, ''))
    : undefined;
  const agentPaths =
    foundAgentPaths ??
    (discoveredAgents && discoveredAgents.repository === repositoryWithoutPath
      ? discoveredAgents.paths
      : []);
  const currentPath = repoSource?.source.path ?? '';
  const onlyAgentChosen = agentPaths.length === 1 && agentPaths[0] === currentPath;
  const noAgentOnRef = foundAgentPaths?.length === 0;
  const pathHasNoAgent = foundAgentPaths !== undefined && !foundAgentPaths.includes(currentPath);
  const agentNotChosenYet = pathHasNoAgent && !noAgentOnRef && currentPath === '';

  const agentSearchProblem = ((): string | undefined => {
    if (agentSearchError) {
      const reason = getErrorMessage(agentSearchError).replace(/\.+$/, '');
      const message = `Could not look for agents: ${reason}.`;
      if (!agentLookup || !isBadRequestError(agentSearchError)) {
        return message;
      }
      const storage = gitStorageConfig(
        { ...agentLookup, path: '' },
        agentLookup.sshKeySecret,
        agentLookup.knownHosts
      );
      return `${message} ${accessHint(storage)}`;
    }
    if (noAgentOnRef) {
      return `No ${AGENT_CONFIG_FILENAME} on ${committedSsh?.ref ?? 'the default branch'}. Add one, or name another branch or tag after @ in the repository URL, then check again.`;
    }
    if (pathHasNoAgent && !agentNotChosenYet) {
      return `${currentPath} has no ${AGENT_CONFIG_FILENAME}. Choose a directory that has one.`;
    }
    return undefined;
  })();
  const agentSearchHelp = ((): string | undefined => {
    if (searchingAgents) {
      return 'Looking for agents in the repository…';
    }
    if (agentNotChosenYet) {
      return `The repository root has no ${AGENT_CONFIG_FILENAME}. Choose the directory of the agent to register.`;
    }
    if (isSsh && knownHosts && !watchedSshKeySecret) {
      return 'Choose an SSH private key to look for agents in the repository.';
    }
    return undefined;
  })();
  const canRetryAgentSearch = agentSearchError !== null && !retryCannotHelp(agentSearchError);

  const hostUntrusted = isSsh && !knownHosts;
  const repoReady = Boolean(
    repoSource &&
    (!isSsh ||
      (watchedSshKeySecret &&
        knownHosts &&
        !searchingAgents &&
        !agentSearchError &&
        !pathHasNoAgent))
  );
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
    setDiscoveredAgents(null);
    setTracedAgent('');
    setUploadNeedsModel(false);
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
    setConfigPath(resolution.path);
    setEntries(collected);
  };

  const acceptPicked = (picked: PickedFile[], superseded: () => boolean) =>
    acceptEntries(collectAgentEntries(picked), selectionRootName(picked), superseded);

  const onRepoUrlBlur = () => {
    setRepoBlurred(true);
    setCommittedSsh(repoSource?.kind === 'ssh' ? repoSource.source : undefined);
    if (!repoSource || watchedName?.trim()) return;
    setValue('name', agentNameFromRepository(repoSource), { shouldValidate: true });
  };

  const chooseAgentPath = (value: string) => {
    if (!repoSource) {
      return;
    }
    const chosen = withRepositoryPath(repoSource, value === ROOT_AGENT_PATH ? '' : value);
    const name = watchedName?.trim();
    if (!name || name === agentNameFromRepository(repoSource)) {
      setValue('name', agentNameFromRepository(chosen), { shouldValidate: true });
    }
    setValue('repoUrl', formatRepositorySource(chosen), { shouldValidate: true });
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
      if (error instanceof AgentConfigNotFoundError && repoSource) {
        const root = repoSource.source.path;
        setDiscoveredAgents({
          repository: formatRepositorySource(withRepositoryPath(repoSource, '')),
          paths: error.directories.map((directory) => (root ? `${root}/${directory}` : directory)),
        });
      }
    }
  };

  // An agent seen only in telemetry has no config to register, and the platform defaults an
  // empty one to nat-workflow-v1. It exists so its traces, evaluations and insights attach to a
  // real agent; deploying or chatting with it still needs a config.
  const createFromTraces = async () => {
    if (!tracedAgent) return;
    deployAfterCreate.current = null;
    await createTracedAgent({ workspace, data: { name: tracedAgent, config: {} } }).catch(() => {
      // Rendered in the error banner.
    });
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

  const errorBannerRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (errorMessage) {
      errorBannerRef.current?.scrollIntoView?.({ block: 'nearest' });
    }
  }, [errorMessage]);

  const busy = isPending || isCreatingTraced || deployOnCreate.isDeploying;
  const awaitingDeployModes = deployOnCreate.blocksSubmit(Boolean(watchedDeploy));
  const awaitingModel = needsModel && !watchedDefaultModel;

  const defaultModelField = needsModel ? (
    <Controller
      control={control}
      name="defaultModel"
      render={({ field }) => (
        <FormField
          slotLabel="Model"
          slotHelp={
            DEFAULT_MODEL
              ? `Used wherever ${AGENT_CONFIG_FILENAME} sets a model to ${DEFAULT_MODEL_PLACEHOLDER}. Starts as the platform's default model.`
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

  const deployFields = (
    <DeployOnCreateFields
      deployOnCreate={deployOnCreate}
      deployControllerProps={{ control, name: 'deploy' }}
      modeControllerProps={{ control, name: 'deploymentMode' }}
    />
  );

  return (
    <>
      <FormModal
        open={open}
        onClose={resetAndClose}
        className="w-[800px] max-w-[90vw]"
        title="Register an agent with NeMo Helix"
        submitButtonText={replaceOrphan ? 'Replace and register' : 'Register'}
        onSubmit={(event) => {
          // The traced-agent choice is not part of the upload form, so it submits on its own
          // rather than through a resolver that would reject the empty name field.
          if (onTracesTab) {
            event.preventDefault();
            void createFromTraces();
            return;
          }
          handleSubmit(onSubmit)(event);
        }}
        disabled={busy}
        loading={busy}
        submitDisabled={
          onGitTab
            ? !repoReady || awaitingDeployModes || awaitingModel
            : onTracesTab
              ? !tracedAgent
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
            if (isNewAgentTab(value)) {
              setTab(value);
            }
          }}
        >
          <TabsList aria-label="Ways to register an agent">
            <TabsTrigger value="upload">Register with code upload</TabsTrigger>
            <TabsTrigger value="git">Register from Git</TabsTrigger>
            <TabsTrigger value="imported-traces">Register from traces</TabsTrigger>
            <TabsTrigger value="coding-agent-prompt">Coding agent prompt</TabsTrigger>
          </TabsList>

          <TabsContent value="upload" className="items-stretch p-0 pt-density-lg">
            <Stack gap="density-md">
              <Text kind="label/semibold/md">Select agent config files</Text>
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
                placeholder="github.com/owner/repo or git@host:org/repo.git"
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
              {isSsh || agentPaths.length > 0 ? (
                <FormField
                  slotLabel="Agent directory"
                  slotHelp={agentSearchHelp}
                  status={agentSearchProblem ? 'error' : undefined}
                  slotError={agentSearchProblem}
                >
                  <Flex align="center" gap="density-sm" className="w-full">
                    <Select
                      aria-label="Agent directory"
                      className="flex-1"
                      value={agentPaths.includes(currentPath) ? currentPath || ROOT_AGENT_PATH : ''}
                      onValueChange={chooseAgentPath}
                      disabled={
                        isPending || hostUntrusted || agentPaths.length === 0 || onlyAgentChosen
                      }
                      placeholder="Select an agent directory"
                      items={agentPaths.map((path) => ({
                        value: path || ROOT_AGENT_PATH,
                        children: path || 'Repository root',
                      }))}
                    />
                    {canRetryAgentSearch || (pathHasNoAgent && !agentNotChosenYet) ? (
                      <Button
                        kind="secondary"
                        size="small"
                        type="button"
                        disabled={isPending}
                        onClick={() => void agentSearch.refetch()}
                      >
                        <Refresh size="14" aria-hidden />
                        {canRetryAgentSearch ? 'Retry' : 'Check again'}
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
            {!tracedAgents.isLoading && tracedAgents.names.length === 0 ? (
              // The min-height gives the panel something to center within; the tab's content
              // is otherwise only as tall as this sentence.
              <Flex
                direction="col"
                align="center"
                justify="center"
                className="min-h-[220px] w-full text-center"
                data-testid="no-traced-agents"
              >
                <Text kind="body/regular/md" color="subtle" className="max-w-[64ch]">
                  No traces with agent.name parameter found. You can import traces with the intake
                  trace import skill to get started.
                </Text>
              </Flex>
            ) : (
              <Stack gap="density-sm">
                <Label>Unregistered agents that appear in ingested traces</Label>
                <Select
                  aria-label="Agent from imported traces"
                  value={tracedAgent}
                  onValueChange={(value) => {
                    resetTracedMutation();
                    setTracedAgent(value);
                  }}
                  disabled={isCreatingTraced || tracedAgents.isLoading}
                  placeholder={tracedAgents.isLoading ? 'Loading...' : 'Select an agent'}
                  items={tracedAgents.names.map((name) => ({ value: name, children: name }))}
                />
              </Stack>
            )}
          </TabsContent>

          <TabsContent value="coding-agent-prompt" className="items-stretch p-0 pt-density-lg">
            <CodingAgentPromptEditor
              prompt={agentIntegrationPrompt({ workspace, baseUrl: PLATFORM_BASE_URL })}
            />
          </TabsContent>
        </TabsRoot>
        {onCreateTab && errorMessage && (
          <Banner ref={errorBannerRef} kind="inline" status="error">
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
