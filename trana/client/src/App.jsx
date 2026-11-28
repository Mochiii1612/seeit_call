import SiteHeader from "./components/SiteHeader.jsx";
import Hero from "./components/Hero.jsx";
import ContactSection from "./components/ContactSection.jsx";
import SiteFooter from "./components/SiteFooter.jsx";

/**
 * One scrolling landing page. Sections are added here in page order — the
 * remaining ones (value props, how it works, features, comparison, use cases,
 * pricing) slot between <Hero /> and <ContactSection />.
 */
export default function App() {
  return (
    <>
      <a
        href="#main"
        className="sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-4 focus:z-[60] focus:rounded-sm focus:bg-jade focus:px-4 focus:py-2 focus:font-medium focus:text-ink"
      >
        Skip to content
      </a>

      <SiteHeader />

      <main id="main">
        <Hero />
        <ContactSection />
      </main>

      <SiteFooter />
    </>
  );
}
