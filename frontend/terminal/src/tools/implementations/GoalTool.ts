/**
 * @fileoverview Goal 工具渲染实现（get_goal）
 *
 * 将 get_goal 的 JSON 输出解析为人类可读摘要（目标 / 状态 / 续跑次数），
 * 替代原始 JSON 回退。
 *
 * @module tools/implementations/GoalTool
 */

import type {Tool} from '../ToolInterface.js';

/** 目标文本在摘要中的截断长度 */
const OBJECTIVE_MAX_CHARS = 60;

/** 解析后的 goal 字段 */
interface GoalFields {
	objective?: unknown;
	status?: unknown;
	continuations?: unknown;
	tokens_used?: unknown;
	token_budget?: unknown;
}

function truncate(text: string, max: number): string {
	return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

/** 解析 get_goal 输出的 goal 对象；不可解析或无目标时返回 null */
function parseGoal(result: string): GoalFields | null {
	let data: unknown;
	try {
		data = JSON.parse(result);
	} catch {
		return null;
	}
	if (typeof data !== 'object' || data === null) return null;
	const goal = (data as Record<string, unknown>).goal;
	if (typeof goal !== 'object' || goal === null) return null;
	return goal as GoalFields;
}

function renderGoalSummary(goal: GoalFields): string {
	const status = String(goal.status ?? 'unknown');
	const continuations = String(goal.continuations ?? '0');
	const used = String(goal.tokens_used ?? '0');
	const budgetRaw = goal.token_budget;
	const budget = budgetRaw == null ? 'unbounded' : String(budgetRaw);
	return `Status: ${status} · Continuations: ${continuations} · Tokens: ${used}/${budget}`;
}

function renderGoalResult(result: string): string {
	const goal = parseGoal(result);
	if (!goal) {
		return result.split('\n').find((l) => l.trim()) ?? '(No output)';
	}
	const objective = String(goal.objective ?? '');
	if (!objective) {
		return 'No goal set';
	}
	return `Objective: ${truncate(objective, OBJECTIVE_MAX_CHARS)}\n${renderGoalSummary(goal)}`;
}

export const getGoalTool: Tool = {
	name: 'get_goal',
	displayName: () => 'GetGoal',
	renderToolUseMessage: () => '',
	renderToolResultMessage: renderGoalResult,
	getActivityDescription: () => 'Reading goal',
};
