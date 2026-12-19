/**
 * 盯盘行在提交前的两条判据：仓位上限的合法区间、这行到底能不能删。
 *
 * 两处判据都跟后端对齐，页面只负责摆控件与上屏提示：
 * - 仓位上限与 ``fusion.monitor.watch.validate()`` 同口径，大于 0 且不超过 100，越界拒绝不夹取；
 * - 派生行来自自选股 / 持仓的兜底集合，库里没有行，删除路径必须直接拒绝。
 */

/** 输入框的步进上下界；保存期判据见 ``checkPositionSizePct``。 */
export const MIN_POSITION_SIZE_PCT = 1
export const MAX_POSITION_SIZE_PCT = 100

/** 输入框预填值：弹窗打开时输入框里就写着，用户看得见也改得动；保存期不拿它兜任何非法输入。 */
export const DEFAULT_POSITION_SIZE_PCT = 20

export const POSITION_SIZE_REQUIRED = '请填写单标的仓位上限：大于 0 且不超过 100，可带小数'
export const POSITION_SIZE_OUT_OF_RANGE = `单标的仓位上限须大于 0 且不超过 ${MAX_POSITION_SIZE_PCT}，请填 0 以上、${MAX_POSITION_SIZE_PCT} 以内（可带小数）`
/** 写法不认识那桶：``abc`` / ``0x14`` / ``1e1`` / ``+5`` 不是「太大或太小」，是压根没看懂，别再拿区间搪塞。 */
export const POSITION_SIZE_NOT_DECIMAL = '请填写十进制数字（如 12.5）；0x14、1e1、+5、abc 这类写法不认'

/** 十进制字面量：整数或小数，不带正负号、不带指数、不带进制前缀。 */
const DECIMAL_LITERAL = /^\d+(?:\.\d+)?$/

/** 带负号的十进制字面量：写法认识，只是这个数落在区间外（≤ 0），归区间那桶而不是格式那桶。 */
const NEGATIVE_DECIMAL_LITERAL = /^-\d+(?:\.\d+)?$/

/** 被拒的三种由头：没填、数不在区间里、写法不认识——三句话互不顶替。 */
export type PositionSizeReason = 'required' | 'out-of-range' | 'not-decimal'

/** 校验结论：合法时带校验过的数值，非法时带原因码与一句对得上原因的话。 */
export type PositionSizeCheck =
    | { ok: true; value: number }
    | { ok: false; reason: PositionSizeReason; message: string }

/**
 * 仓位上限的唯一校验入口：空值、非数字、≤ 0、> 100 一律在保存期拒绝。
 * 不夹取、不回落默认值——把 150 悄悄存成 100 等于替用户改了数，
 * 用户看不到自己填错了；非法输入原样留在输入框里，由用户自己改成合法值。
 */
export function checkPositionSizePct(raw: number | string | null | undefined): PositionSizeCheck {
    const text = typeof raw === 'string' ? raw.trim() : raw
    if (text === null || text === undefined || text === '') {
        return { ok: false, reason: 'required', message: POSITION_SIZE_REQUIRED }
    }
    // 只认十进制字面量：Number('0x14') 是 20、Number('1e1') 是 10，那都不是用户看着输入框敲下的数
    if (typeof text === 'string' && !DECIMAL_LITERAL.test(text)) {
        // 负号是认识的写法、只是数落在区间外（≤ 0）；其余写法是没看懂，提示格式而不是提示区间
        return NEGATIVE_DECIMAL_LITERAL.test(text)
            ? { ok: false, reason: 'out-of-range', message: POSITION_SIZE_OUT_OF_RANGE }
            : { ok: false, reason: 'not-decimal', message: POSITION_SIZE_NOT_DECIMAL }
    }
    const value = Number(text)
    if (!Number.isFinite(value) || value <= 0 || value > MAX_POSITION_SIZE_PCT) {
        return { ok: false, reason: 'out-of-range', message: POSITION_SIZE_OUT_OF_RANGE }
    }
    return { ok: true, value }
}

/** 删除路径要用的那一行的形状：id 只有库行才有。 */
export type WatchRowRef = { symbol: string; persisted: boolean; id?: number }

export type WatchRemovalPlan = { kind: 'delete'; id: number } | { kind: 'refuse'; message: string }

/**
 * 一行能不能删、删哪个 id。派生行来自自选股 / 持仓的兜底集合，库里根本没有对应的行：
 * 给它写一条 enabled=0 等于凭空落一条幻影配置，之后还会永久压住兜底集合，
 * 所以这里直接拒，一个写请求都不发。
 */
export function planWatchRemoval(watch: WatchRowRef): WatchRemovalPlan {
    if (!watch.persisted || !watch.id) {
        return {
            kind: 'refuse',
            message: `${watch.symbol} 的监控来自自选股 / 持仓的自动兜底，库里没有配置可删；请先用「新增监控」为它建一条配置`,
        }
    }
    return { kind: 'delete', id: watch.id }
}
