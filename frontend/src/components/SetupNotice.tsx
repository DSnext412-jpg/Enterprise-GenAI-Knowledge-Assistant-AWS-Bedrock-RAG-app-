export default function SetupNotice() {
  return (
    <div className="center-screen">
      <div className="card setup-card">
        <h1>Frontend is not configured</h1>
        <p>
          This build has no Cognito or API configuration. Run the deployment, then generate the environment file and
          rebuild:
        </p>
        <pre>
          <code>{`cd infra
cdk deploy --context stage=dev

cd ..
python scripts/write_frontend_env.py
cd frontend
npm install
npm run dev`}</code>
        </pre>
        <p className="muted">
          The script reads <code>cdk-outputs.json</code> and writes <code>frontend/.env</code>.
        </p>
      </div>
    </div>
  );
}
