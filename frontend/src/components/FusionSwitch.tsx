export default function FusionSwitch({
    checked,
    disabled,
    onChange,
    label,
}: {
    checked: boolean
    disabled?: boolean
    onChange: (next: boolean) => void
    label: string
}) {
    return (
        <button
            type="button"
            role="switch"
            aria-checked={checked}
            aria-label={label}
            disabled={disabled}
            onClick={() => onChange(!checked)}
            className={`relative inline-flex h-5 w-9 shrink-0 items-center rounded-full transition ${
                checked ? 'bg-blue-600' : 'bg-[color:var(--slate-300)] dark:bg-[color:var(--slate-600)]'
            } ${disabled ? 'cursor-not-allowed opacity-60' : ''}`}
        >
            <span
                className={`inline-block h-3.5 w-3.5 transform rounded-full bg-white transition ${
                    checked ? 'translate-x-4' : 'translate-x-0.5'
                }`}
            />
        </button>
    )
}
