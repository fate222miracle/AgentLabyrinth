import type { MetaResponse } from './apiContracts';

// ADR-050, BatchPlan 1.0. Single-run candidates cannot replace a fixed seat.
const lineup = [
  ['coding-minimax-m2.7-free', 'MiniMax M2.7'],
  ['coding-minimax-m3-free', 'MiniMax M3'],
  ['coding-glm-5.3-free', 'GLM 5.3'],
  ['coding-glm-5.3-flash-free', 'GLM 5.3 Flash'],
] as const;

export function batchCandidates(meta: MetaResponse | null) {
  if (!meta) return { enabled: false, message: '等待可用的任务和模型目录。' };
  const gallery = meta.tasks.find(task => task.suite === 'gridworld' && task.id === 'key-door-002-v1');
  if (!gallery) return { enabled: false, message: '本次目录未列出回廊档案室。' };
  const allowed = gallery.allowed_model_ids;
  if (!allowed) return { enabled: false, message: '当前目录未提供本关允许的模型名单。' };
  const listed = new Set(meta.models.filter(model => model.provider === 'aihubmix').map(model => model.id));
  const missing = lineup.filter(([id]) => !allowed.includes(id) || !listed.has(id));
  const count = lineup.length - missing.length;
  if (!count) return { enabled: false, message: '当前没有符合固定名单的 AIHubMix 候选。单局模型不能替代批次席位。' };
  const detail = missing.length ? `未匹配 ${missing.map(([, name]) => name).join('、')}。` : '';
  return {
    enabled: true,
    message: `目录匹配 ${count}/4。${detail}启动时服务端会检查存储、本地允许名单和模型可用性，可能只运行部分席位。`,
  };
}
