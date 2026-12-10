/**
 * 同伴工作区展示用的纯函数投影；不依赖 peer-workspace-contracts，
 * 泛型让调用方携带自己的扩展字段（mode/access 等）原样流过。
 */

export type WorkspacePhaseName = 'planning' | 'writer' | 'consumer';

export interface WorkspacePhaseInput {
  phase: string;
  phase_index: number;
  session_id: string;
  segment_id: string;
  turn_id: string | null;
  run_id: string | null;
  status: string;
  is_current: boolean;
  mode?: string | null;
  access?: string | null;
  baseline_source?: string | null;
}

export interface WorkspaceExecutionInput {
  current_phase: WorkspacePhaseName | null;
  source_run_id: string | null;
}

export interface WorkspacePhaseProjection<P extends WorkspacePhaseInput> {
  current: P | null;
  writer: P | null;
  /** 除 current 外的全部 phase，按 phase_index 升序 */
  history: P[];
  error: string | null;
}

export function projectWorkspacePhases<P extends WorkspacePhaseInput>(
  execution: WorkspaceExecutionInput & { phases: readonly P[] },
): WorkspacePhaseProjection<P> {
  const fail = (error: string): WorkspacePhaseProjection<P> => ({
    current: null, writer: null, history: [], error,
  });
  const phases = [...execution.phases].sort((a, b) => a.phase_index - b.phase_index);
  const flagged = phases.filter((p) => p.is_current === true);
  if (flagged.length > 1) return fail('多个 phase 同时标记 is_current，无法确定当前阶段');
  const current = flagged[0] ?? null;
  if ((execution.current_phase === null) !== (current === null)) {
    return fail('current_phase 与 is_current 的 phase 不一致');
  }
  if (current !== null && current.phase !== execution.current_phase) {
    return fail('current_phase 与 current.phase 不一致');
  }
  // writer 仅由 source_run_id 精确对应；缺失时不从历史 writer 推断
  let writer: P | null = null;
  if (execution.source_run_id !== null) {
    const matched = phases.filter((p) => p.phase === 'writer' && p.run_id === execution.source_run_id);
    if (matched.length === 0) return fail('source_run_id 没有对应的 writer phase');
    if (matched.length > 1) return fail('source_run_id 命中多个 writer phase');
    writer = matched[0] ?? null;
  }
  return { current, writer, history: phases.filter((p) => p !== current), error: null };
}

export interface WorkspaceActionInput {
  id: string;
  state: string;
  operation_session_id: string | null;
  operation_turn_id: string | null;
  operation_run_id: string | null;
}

export interface WorkspaceApprovalTarget {
  sessionId: string;
  turnId: string;
  runId: string;
}

export interface WorkspaceActionObservation {
  /** 无可用审批目标时为 true，界面只做观察展示 */
  observeOnly: boolean;
  approvalTarget: WorkspaceApprovalTarget | null;
}

/** 只有 accepted 且三个操作 ID 齐全才给审批目标；unknown 等其他状态一律只观察，不从 writer/consumer/launch 猜。 */
export function workspaceActionObservation(action: WorkspaceActionInput): WorkspaceActionObservation {
  const target: WorkspaceApprovalTarget | null =
    action.state === 'accepted' &&
    isFilled(action.operation_session_id) &&
    isFilled(action.operation_turn_id) &&
    isFilled(action.operation_run_id)
      ? { sessionId: action.operation_session_id, turnId: action.operation_turn_id, runId: action.operation_run_id }
      : null;
  return { observeOnly: target === null, approvalTarget: target };
}

function isFilled(value: string | null): value is string {
  return typeof value === 'string' && value.length > 0;
}

export interface WorkspaceFileChunk {
  /** 完整文件的 base64 字节；offset/size 用于完整性校验，不做流式拼接 */
  data: string;
  offset: number;
  size: number;
  eof: boolean;
}

export interface WorkspaceTextDecoding {
  text: string;
  /** 仅 file 为 null 时 true，与空文件区分 */
  missing: boolean;
  binary: boolean;
}

const BINARY_HINT = '二进制文件，无法以文本预览';
const INCOMPLETE_HINT = '内容尚未完整读取';

/**
 * 只接受完整文件：offset=0、eof=true、base64 解码字节数与 size 一致，
 * 否则返回“内容尚未完整读取”，由调用方继续拉取，本函数不做流式拼接。
 * NUL 字节、非法 UTF-8 或 base64 解不开都按二进制提示。
 */
export function decodeWorkspaceText(file: WorkspaceFileChunk | null): WorkspaceTextDecoding {
  if (file === null) return { text: '', missing: true, binary: false };
  if (file.offset !== 0 || !file.eof) return { text: INCOMPLETE_HINT, missing: false, binary: false };
  let bytes: Uint8Array;
  try {
    const raw = atob(file.data);
    bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i += 1) bytes[i] = raw.charCodeAt(i);
  } catch {
    return { text: BINARY_HINT, missing: false, binary: true };
  }
  if (bytes.length !== file.size) return { text: INCOMPLETE_HINT, missing: false, binary: false };
  for (let i = 0; i < bytes.length; i += 1) {
    if (bytes[i] === 0) return { text: BINARY_HINT, missing: false, binary: true };
  }
  try {
    return { text: new TextDecoder('utf-8', { fatal: true }).decode(bytes), missing: false, binary: false };
  } catch {
    return { text: BINARY_HINT, missing: false, binary: true };
  }
}
