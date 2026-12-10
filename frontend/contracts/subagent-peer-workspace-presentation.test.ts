import { describe, expect, it } from 'vitest';
import {
  decodeWorkspaceText,
  projectWorkspacePhases,
  workspaceActionObservation,
  type WorkspacePhaseInput,
} from '../src/lib/peer-workspace-presentation';

function phase(
  overrides: Partial<WorkspacePhaseInput> & Pick<WorkspacePhaseInput, 'phase' | 'phase_index'>,
): WorkspacePhaseInput {
  return {
    session_id: 'sess-1',
    segment_id: `seg-${overrides.phase_index}`,
    turn_id: null,
    run_id: null,
    status: 'finished',
    is_current: false,
    ...overrides,
  };
}

describe('projectWorkspacePhases', () => {
  it('consumer 为 current、writer finished 时正确给出 writer 与历史', () => {
    const planning = phase({ phase: 'planning', phase_index: 0 });
    const writer = phase({ phase: 'writer', phase_index: 1, run_id: 'run-w', status: 'finished' });
    const consumer = phase({ phase: 'consumer', phase_index: 2, is_current: true, status: 'running' });
    const result = projectWorkspacePhases({
      current_phase: 'consumer',
      source_run_id: 'run-w',
      phases: [consumer, planning, writer],
    });
    expect(result.error).toBeNull();
    expect(result.current).toBe(consumer);
    expect(result.writer).toBe(writer);
    expect(result.writer?.status).toBe('finished');
    expect(result.history).toEqual([planning, writer]);
  });

  it('历史 phase 不会被当成 current，source_run_id 缺失时不推断 writer', () => {
    const planning = phase({ phase: 'planning', phase_index: 0, is_current: true });
    const writer = phase({ phase: 'writer', phase_index: 1, run_id: 'run-w' });
    const consumer = phase({ phase: 'consumer', phase_index: 2 });
    const result = projectWorkspacePhases({
      current_phase: 'planning',
      source_run_id: null,
      phases: [planning, writer, consumer],
    });
    expect(result.error).toBeNull();
    expect(result.current).toBe(planning);
    expect(result.writer).toBeNull();
    expect(result.history).toEqual([writer, consumer]);
  });

  it('非法输入返回 error 且不猜', () => {
    const mismatch = projectWorkspacePhases({
      current_phase: 'writer',
      source_run_id: null,
      phases: [phase({ phase: 'consumer', phase_index: 0, is_current: true })],
    });
    expect(mismatch.error).not.toBeNull();
    expect(mismatch.current).toBeNull();
    expect(mismatch.writer).toBeNull();
    expect(mismatch.history).toEqual([]);

    const orphanSource = projectWorkspacePhases({
      current_phase: null,
      source_run_id: 'run-x',
      phases: [phase({ phase: 'consumer', phase_index: 0, run_id: 'run-c' })],
    });
    expect(orphanSource.error).not.toBeNull();

    const duplicated = projectWorkspacePhases({
      current_phase: 'writer',
      source_run_id: null,
      phases: [
        phase({ phase: 'writer', phase_index: 0, is_current: true }),
        phase({ phase: 'consumer', phase_index: 1, is_current: true }),
      ],
    });
    expect(duplicated.error).not.toBeNull();
    expect(duplicated.current).toBeNull();
  });
});

describe('workspaceActionObservation', () => {
  it('unknown 状态只观察，不从 launch 等其他状态猜目标', () => {
    expect(
      workspaceActionObservation({
        id: 'a1',
        state: 'unknown',
        operation_session_id: null,
        operation_turn_id: null,
        operation_run_id: null,
      }),
    ).toEqual({ observeOnly: true, approvalTarget: null });
    expect(
      workspaceActionObservation({
        id: 'a2',
        state: 'launch',
        operation_session_id: 'sess-1',
        operation_turn_id: 'turn-1',
        operation_run_id: 'run-1',
      }),
    ).toEqual({ observeOnly: true, approvalTarget: null });
  });

  it('accepted 且三个操作 ID 齐全才有审批目标，缺一不可', () => {
    const full = {
      id: 'a3',
      state: 'accepted',
      operation_session_id: 'sess-7',
      operation_turn_id: 'turn-9',
      operation_run_id: 'run-3',
    };
    expect(workspaceActionObservation(full)).toEqual({
      observeOnly: false,
      approvalTarget: { sessionId: 'sess-7', turnId: 'turn-9', runId: 'run-3' },
    });
    expect(workspaceActionObservation({ ...full, operation_turn_id: null }).approvalTarget).toBeNull();
    expect(workspaceActionObservation({ ...full, operation_run_id: '' }).approvalTarget).toBeNull();
  });
});

describe('decodeWorkspaceText', () => {
  it('缺失区别于空文件，完整文件正常解码；分页或字节数不符按未读完整，坏字节与 NUL 判二进制', () => {
    expect(decodeWorkspaceText(null)).toEqual({ text: '', missing: true, binary: false });
    expect(decodeWorkspaceText({ data: '', offset: 0, size: 0, eof: true })).toEqual({
      text: '',
      missing: false,
      binary: false,
    });
    expect(decodeWorkspaceText({ data: '5Lit5paH', offset: 0, size: 6, eof: true })).toEqual({
      text: '中文',
      missing: false,
      binary: false,
    });
    expect(decodeWorkspaceText({ data: '5A', offset: 0, size: 1, eof: false })).toEqual({
      text: '内容尚未完整读取',
      missing: false,
      binary: false,
    });
    expect(decodeWorkspaceText({ data: 'aGVsbG8=', offset: 4, size: 5, eof: true })).toEqual({
      text: '内容尚未完整读取',
      missing: false,
      binary: false,
    });
    expect(decodeWorkspaceText({ data: '5Lit', offset: 0, size: 5, eof: true })).toEqual({
      text: '内容尚未完整读取',
      missing: false,
      binary: false,
    });
    expect(decodeWorkspaceText({ data: '/w==', offset: 0, size: 1, eof: true }).binary).toBe(true);
    expect(decodeWorkspaceText({ data: 'AA==', offset: 0, size: 1, eof: true }).binary).toBe(true);
    expect(decodeWorkspaceText({ data: 'not base64!!', offset: 0, size: 9, eof: true }).binary).toBe(true);
  });
});
