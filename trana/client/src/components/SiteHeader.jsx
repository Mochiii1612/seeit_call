import Wordmark from "./Wordmark.jsx";
import Button from "./ui/Button.jsx";

// Section links get added here as each section lands, so the nav never points
// at an anchor that does not exist yet.
const NAV_LINKS = [];

export default function SiteHeader() {
  return (
    <header className="sticky top-0 z-50 border-b border-line/70 bg-ink/80 backdrop-blur-md">
      <div className="mx-auto flex h-16 max-w-6xl items-center justify-between px-5 sm:px-8">
        <a href="#top" className="rounded-sm" aria-label="Trana — back to top">
          <Wordmark />
        </a>

        <div className="flex items-center gap-6">
          {NAV_LINKS.length > 0 && (
            <nav aria-label="Sections" className="hidden items-center gap-6 md:flex">
              {NAV_LINKS.map((link) => (
                <a
                  key={link.href}
                  href={link.href}
                  className="rounded-sm text-sm text-mist transition-colors hover:text-chalk"
                >
                  {link.label}
                </a>
              ))}
            </nav>
          )}

          <Button href="#contact" size="md">
            Book a demo
          </Button>
        </div>
      </div>
    </header>
  );
}
