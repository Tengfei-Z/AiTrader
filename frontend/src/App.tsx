import ConsolePage from '@pages/Console';
import { BRAND_NAME, BRAND_TAGLINE } from '@utils/branding';
import RocketBadge from '@components/RocketBadge';

const App = () => {
  return (
    <>
      <header className="header">
        <div className="header-brand">
          <RocketBadge />
          <div className="header-identity">
            <span className="header-logo">{BRAND_NAME}</span>
            <span className="header-subtitle">{BRAND_TAGLINE}</span>
          </div>
        </div>
      </header>
      <main className="content">
        <ConsolePage />
      </main>
    </>
  );
};

export default App;
