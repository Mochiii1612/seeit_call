import Wordmark from "./Wordmark.jsx";

// Placeholder footer so the page has a proper end. The full version — nav
// columns, legal links — lands with the rest of the sections.
export default function SiteFooter() {
  return (
    <footer className="border-t border-line/60 bg-ink-soft/50">
      <div className="mx-auto flex max-w-6xl flex-col gap-6 px-5 py-10 sm:flex-row sm:items-center sm:justify-between sm:px-8">
        <div>
          <Wordmark />
          <p className="mt-3 max-w-sm text-sm leading-relaxed text-mist">
            An AI calling platform for Indian businesses.
          </p>
        </div>
        <p className="text-sm text-mist">© {new Date().getFullYear()} Trana</p>
      </div>
    </footer>
  );
}
