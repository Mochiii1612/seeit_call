const BASE =
  "inline-flex items-center justify-center gap-2 rounded-sm font-medium tracking-tight " +
  "transition-colors duration-150 disabled:cursor-not-allowed disabled:opacity-55";

const SIZES = {
  md: "h-11 px-5 text-sm",
  lg: "h-13 px-7 text-base",
};

const VARIANTS = {
  primary: "bg-jade text-ink hover:bg-chalk",
  ghost: "border border-line-bright text-chalk hover:border-jade hover:text-jade",
};

/**
 * Renders an <a> when given an href, otherwise a <button>. Keeping this in one
 * place means the focus ring and hit area stay identical across the page.
 */
export default function Button({
  href,
  variant = "primary",
  size = "md",
  className = "",
  children,
  ...props
}) {
  const classes = `${BASE} ${SIZES[size]} ${VARIANTS[variant]} ${className}`;

  if (href) {
    return (
      <a href={href} className={classes} {...props}>
        {children}
      </a>
    );
  }

  return (
    <button className={classes} {...props}>
      {children}
    </button>
  );
}
