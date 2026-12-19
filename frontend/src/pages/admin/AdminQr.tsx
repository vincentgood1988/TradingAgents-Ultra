import { QRCodeSVG } from 'qrcode.react'

const QR_SIZE = 132
const QR_MARGIN = 2

/** 画的是后端签发的 otpauth 链接：种子、issuer 与账号都取自签发结果，前端不重拼。 */
export default function AdminQr({ uri }: { uri: string }) {
    return (
        <div className="admin-qr">
            {uri ? (
                <QRCodeSVG
                    value={uri}
                    size={QR_SIZE}
                    level="M"
                    marginSize={QR_MARGIN}
                    bgColor="#FFFFFF"
                    fgColor="#000000"
                    aria-label="动态验证器绑定二维码"
                />
            ) : (
                <span className="tiny muted">密钥读取中…</span>
            )}
        </div>
    )
}
