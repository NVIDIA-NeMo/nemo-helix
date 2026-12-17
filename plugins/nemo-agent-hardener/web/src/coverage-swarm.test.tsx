// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  eventData: undefined as Record<string, unknown> | undefined,
  eventConfig: null as Record<string, any> | null,
}));

vi.mock('@agent-hardener/generated/api', () => ({
  useAgentHardenerGetEvents: (
    _workspace: string,
    _run: string,
    _params: unknown,
    options: Record<string, any>
  ) => {
    state.eventConfig = options;
    return { data: state.eventData };
  },
}));
vi.mock('@nvidia/foundations-react-core', () => {
  const Box = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return {
    Badge: Box,
    Button: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
      <button {...props}>{children}</button>
    ),
    Flex: Box,
    Stack: Box,
    Text: Box,
  };
});
vi.mock('@nemo/common', () => ({
  ExpandableMessage: ({ message }: { message: string }) => <div>{message}</div>,
}));

import type { SwarmEvent } from './components/eventTypes';
import { MessageFeed } from './components/swarm/MessageFeed';
import { NodeDetail } from './components/swarm/NodeDetail';
import { SwarmGraph } from './components/swarm/SwarmGraph';
import { useSwarmEvents } from './components/swarm/useSwarmEvents';
import {
  NODES,
  currentActivity,
  deriveSwarmState,
  nodeForAgent,
} from './components/swarm/swarmModel';

const event = (id: number, name: string, payload: Record<string, unknown> = {}, ts?: number): SwarmEvent => ({
  id,
  event: name,
  payload,
  ts,
});

describe('swarm event views', () => {
  it('formats every message-feed event form and tracks running agents', () => {
    const events: SwarmEvent[] = [
      event(1, 'output', { line: 'console line' }, 1),
      event(2, 'output', {}),
      event(3, 'status_started', { label: 'started label' }),
      event(4, 'status_completed', {}),
      event(5, 'phase_started', { phase: 'attackers' }),
      event(6, 'phase_completed', {}),
      event(7, 'agent_started', { agent_name: 'Attacker', agent_role: 'attacker' }),
      event(8, 'agent_progress', { agent_name: 'Attacker', agent_role: 'attacker', message: 'working' }),
      event(9, 'agent_completed', { agent_name: 'Attacker', agent_role: 'attacker', ok: false, duration_seconds: 1.25 }),
      event(10, 'agent_failed', { agent_name: 'Guardrails Defender', agent_role: 'defender', error: 'boom' }),
      event(11, 'agent_exchange', { agent_role: 'attacker', agent_name: 'Attacker', label: 'probe', blocked: true }),
      event(12, 'agent_exchange', { agent_role: 'attacker', agent_name: 'Attacker', blocked: false }),
      event(13, 'llm_call', { agent_name: 'Attacker', agent_role: 'attacker', label: 'judge' }),
      event(14, 'llm_call', { agent_name: 'Attacker', agent_role: 'attacker' }),
      event(15, 'round_started', { round: 2 }),
      event(16, 'round_started', {}),
      event(17, 'round_completed', { success: true }),
      event(18, 'round_completed', { success: false }),
      event(19, 'report_written'),
      event(20, 'attack_summary', { attacks: [1, 2] }),
      event(21, 'attack_summary', {}),
      event(22, 'defender_summary', { defenders: [1] }),
      event(23, 'defender_summary', {}),
      event(24, 'synth_phase', { label: 'recon label' }),
      event(25, 'synth_phase', {}),
      event(26, 'interview_started'),
      event(27, 'interview_completed'),
      event(28, 'victim_control_started'),
      event(29, 'victim_control_completed'),
      event(30, 'custom_event', { count: 2, enabled: true, nested: {} }),
      event(31, 'custom_empty', { nested: {} }),
      event(32, 'agent_started', { agent_name: 'Victim Agent', agent_role: 'victim' }),
      event(33, 'agent_completed', { agent_name: 'Victim Agent', agent_role: 'victim' }),
      event(34, 'agent_started', { agent_name: 'Unknown', agent_role: 'unknown' }),
      event(35, 'agent_started', { agent_name: 'Attacker', agent_role: 'attacker' }),
    ];
    const { rerender } = render(<MessageFeed events={[]} />);
    expect(screen.getByText('Waiting for live events…')).toBeTruthy();
    rerender(<MessageFeed events={events} />);
    expect(screen.getByText('console line')).toBeTruthy();
    expect(screen.getByText(/Now running:/)).toBeTruthy();
    expect(screen.getByText('Attacker')).toBeTruthy();
    expect(screen.getByText(/Custom event/)).toBeTruthy();

    const scroller = document.querySelector('.overflow-auto') as HTMLDivElement;
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, value: 200 });
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 50 });
    Object.defineProperty(scroller, 'scrollTop', { configurable: true, writable: true, value: 10 });
    fireEvent.scroll(scroller);
    expect(scroller.scrollTop).toBe(10);
  });

  it('renders node details for empty, manager, activity, exchange, and LLM-call states', () => {
    const swarm = deriveSwarmState([
      event(1, 'agent_started', { agent_name: 'defender-guardrails', agent_role: 'defender' }),
      event(2, 'agent_completed', { agent_name: 'defender-guardrails', agent_role: 'defender', summary: 'done' }),
      event(3, 'agent_progress', { agent_name: 'defender-guardrails', agent_role: 'defender', message: 'progress' }),
      event(4, 'agent_failed', { agent_name: 'garak-agent-breaker', agent_role: 'attacker', error: 'failed' }),
      event(5, 'agent_exchange', {
        agent_name: 'garak-agent-breaker',
        agent_role: 'attacker',
        request: 'request',
        response: 'response',
        label: 'label',
        ok: false,
        blocked: true,
      }),
      event(6, 'agent_exchange', { agent_name: 'garak-agent-breaker', agent_role: 'attacker', request: '', response: '', ok: true, blocked: false }),
      event(7, 'llm_call', { agent_name: 'garak-agent-breaker', agent_role: 'attacker', request: 'prompt', response: 'completion', label: 'model' }),
      event(8, 'llm_call', { agent_name: 'garak-agent-breaker', agent_role: 'attacker', request: '', response: '' }),
    ]);
    const { rerender } = render(<NodeDetail node={null} swarm={swarm} />);
    expect(screen.getByText(/Select an agent/)).toBeTruthy();

    const manager = NODES.find((node) => node.id === 'attacker_manager')!;
    rerender(<NodeDetail node={manager} swarm={swarm} />);
    expect(screen.getByText('Attacker Manager')).toBeTruthy();
    expect(screen.getByText(/agent/)).toBeTruthy();

    const attacker = NODES.find((node) => node.id === 'attacker')!;
    rerender(<NodeDetail node={attacker} swarm={swarm} />);
    expect(screen.getByText('label')).toBeTruthy();
    expect(screen.getByText('Blocked')).toBeTruthy();
    expect(screen.getByText('LLM calls (2)')).toBeTruthy();

    const emptySwarm = deriveSwarmState([]);
    rerender(<NodeDetail node={attacker} swarm={emptySwarm} />);
    expect(screen.getByText('No activity yet.')).toBeTruthy();
    expect(screen.getByText(/No prompts yet/)).toBeTruthy();

    const defender = NODES.find((node) => node.id === 'guardrails_defender')!;
    rerender(<NodeDetail node={defender} swarm={swarm} />);
    expect(screen.getByText('done')).toBeTruthy();
    expect(screen.getAllByText('progress').length).toBeGreaterThan(0);
    expect(screen.queryByText(/LLM calls/)).toBeNull();
  });
});

describe('SwarmGraph', () => {
  it('renders statuses, edges, counts, zoom, reset, pan, drag, and click selection', () => {
    const swarm = deriveSwarmState([
      event(1, 'phase_started', { phase: 'attackers' }),
      event(2, 'agent_completed', { agent_name: 'garak-agent-breaker', agent_role: 'attacker', ok: false }),
      event(3, 'agent_exchange', { agent_name: 'Attacker', agent_role: 'attacker', request: 'q', response: 'a' }),
      event(4, 'victim_control_completed'),
      event(5, 'report_written'),
    ]);
    swarm.statuses.attacker = 'blocked';
    swarm.statuses.attacker_validator = 'running';
    swarm.statuses.benign_validator = 'success';
    swarm.statuses.summary = 'failed';
    const onSelect = vi.fn();
    const rectSpy = vi.spyOn(SVGSVGElement.prototype, 'getBoundingClientRect').mockReturnValue({
      width: 1000,
      height: 720,
      x: 0,
      y: 0,
      top: 0,
      left: 0,
      right: 1000,
      bottom: 720,
      toJSON: () => ({}),
    } as DOMRect);
    render(<SwarmGraph swarm={swarm} selectedId="attacker" onSelect={onSelect} />);
    const svg = screen.getByRole('img');
    fireEvent.click(screen.getByLabelText('Zoom in'));
    fireEvent.click(screen.getByLabelText('Zoom in'));
    fireEvent.click(screen.getByLabelText('Zoom out'));
    fireEvent.click(screen.getByLabelText('Zoom out'));

    fireEvent.pointerDown(svg, { clientX: 10, clientY: 10 });
    fireEvent.pointerMove(svg, { clientX: 20, clientY: 20 });
    fireEvent.pointerUp(svg, { clientX: 20, clientY: 20 });

    const groups = svg.querySelectorAll('g');
    const nodeGroup = Array.from(groups).find(
      (group) => group.textContent?.includes('Attacker') && group.querySelectorAll('circle').length > 0
    )!;
    fireEvent.pointerDown(nodeGroup, { clientX: 10, clientY: 10 });
    fireEvent.pointerMove(svg, { clientX: 30, clientY: 30 });
    fireEvent.pointerUp(svg, { clientX: 30, clientY: 30 });
    fireEvent.pointerDown(nodeGroup, { clientX: 10, clientY: 10 });
    fireEvent.pointerUp(svg, { clientX: 10, clientY: 10 });
    expect(onSelect).toHaveBeenCalled();

    fireEvent.click(screen.getByLabelText('Reset view'));
    rectSpy.mockReturnValueOnce(null as never);
    fireEvent.pointerMove(svg, { clientX: 40, clientY: 40 });
    rectSpy.mockRestore();
  });
});

describe('swarm hooks and model fold', () => {
  beforeEach(() => {
    state.eventData = undefined;
  });

  it('accumulates numeric events, ignores empty batches, advances the cursor, and resets per run', async () => {
    const { result, rerender } = renderHook(
      ({ run, terminal = false }) => useSwarmEvents('ws', run, terminal),
      { initialProps: { run: 'run1', terminal: false } }
    );
    expect(state.eventConfig?.query.enabled).toBe(true);
    expect(state.eventConfig?.query.refetchInterval).toBe(1000);

    state.eventData = {
      events: [
        { id: 1, event: 'phase_started', payload: { phase: 'attackers' } },
        { id: 'bad', event: 'ignored' },
      ],
    };
    rerender({ run: 'run1', terminal: false });
    await waitFor(() => expect(result.current).toHaveLength(1));
    expect(result.current[0].id).toBe(1);

    state.eventData = { events: [{ id: 2, event: 3, payload: null }] };
    rerender({ run: 'run1', terminal: false });
    await waitFor(() => expect(result.current).toHaveLength(2));
    expect(result.current[1].event).toBe('');

    state.eventData = { events: [{ id: 'bad' }] };
    rerender({ run: 'run1', terminal: false });
    await waitFor(() => expect(result.current).toHaveLength(2));

    rerender({ run: 'run2', terminal: true });
    await waitFor(() => expect(result.current).toHaveLength(0));
    expect(state.eventConfig?.query.refetchInterval).toBe(false);
  });

  it('covers role fallbacks and all lifecycle model branches', () => {
    expect(nodeForAgent({ agent_role: 'attacker' })).toBe('attacker');
    expect(nodeForAgent({ agent_role: 'victim' })).toBe('victim_agent');
    expect(nodeForAgent({ agent_role: 'validator' })).toBe('validator_manager');
    expect(nodeForAgent({ agent_role: 'custom' })).toBeUndefined();
    expect(nodeForAgent({})).toBeUndefined();

    const swarm = deriveSwarmState([
      event(1, 'agent_progress', { agent_name: 'Attacker', agent_role: 'attacker', message: 'step' }),
      event(2, 'agent_progress', { agent_name: 'Attacker', agent_role: 'attacker' }),
      event(3, 'synth_phase', { phase: 'recon' }),
      event(4, 'interview_started'),
      event(5, 'interview_completed'),
      event(6, 'victim_control_started'),
      event(7, 'openshell_upload'),
      event(8, 'relay_policy_upload'),
      event(9, 'victim_control_completed'),
      event(10, 'round_completed', { success: false }),
      event(11, 'report_written'),
      event(12, 'unhandled_event'),
    ]);
    expect(swarm.nodeLogs.attacker?.[0]?.text).toBe('step');
    expect(swarm.statuses.benign_analyzer).toBe('success');
    expect(swarm.statuses.update_victim_agent_policy).toBe('success');
    expect(swarm.statuses.summary).toBe('success');

    expect(currentActivity([
      event(1, 'status_started', { label: 'building' }),
      event(2, 'victim_control_started'),
      event(3, 'victim_control_completed'),
    ])).toBe('Victim deployed');
    expect(currentActivity([event(1, 'status_started', {})])).toBeUndefined();
  });
});
