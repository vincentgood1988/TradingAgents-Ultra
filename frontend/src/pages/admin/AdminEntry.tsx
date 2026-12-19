import { Navigate } from 'react-router-dom'

import { readAdminToken } from '../../services/adminApi'

/** 入口前缀由 App 传入：此处再推导一份会与 App 的取值分叉，勿改回自算。 */
export default function AdminEntry({ basePath }: { basePath: string }) {
    return <Navigate to={readAdminToken() ? `${basePath}/dashboard` : `${basePath}/login`} replace />
}
