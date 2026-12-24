import { useState } from "react";
import {
  Box,
  Button,
  Container,
  ContentLayout,
  Form,
  FormField,
  Header,
  Input,
  SpaceBetween,
  Alert,
} from "@cloudscape-design/components";
import { login } from "../auth";
import { config } from "../config";
import { useStore } from "../store";

/** Cognito username/password login (USER_PASSWORD) — same auth as before. */
export default function Login() {
  const setSession = useStore((s) => s.setSession);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    setError(null);
    setBusy(true);
    try {
      const session = await login(username.trim(), password);
      setSession(session);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Login failed");
    } finally {
      setBusy(false);
    }
  };

  return (
    <ContentLayout
      header={
        <Box padding={{ top: "xxxl" }} textAlign="center">
          <Header variant="h1">{config.appTitle}</Header>
          <Box variant="p" color="text-body-secondary">
            Operator Console
          </Box>
        </Box>
      }
    >
      <Box display="block" margin={{ top: "l" }}>
        <div style={{ maxWidth: 420, margin: "0 auto" }}>
          <Container header={<Header variant="h2">Sign in</Header>}>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                if (!busy) submit();
              }}
            >
              <Form
                actions={
                  <Button variant="primary" loading={busy} formAction="submit">
                    Sign in
                  </Button>
                }
              >
                <SpaceBetween size="m">
                  {error && <Alert type="error">{error}</Alert>}
                  <FormField label="Username">
                    <Input
                      value={username}
                      onChange={({ detail }) => setUsername(detail.value)}
                      autoFocus
                      disabled={busy}
                    />
                  </FormField>
                  <FormField label="Password">
                    <Input
                      value={password}
                      type="password"
                      onChange={({ detail }) => setPassword(detail.value)}
                      disabled={busy}
                    />
                  </FormField>
                </SpaceBetween>
              </Form>
            </form>
          </Container>
        </div>
      </Box>
    </ContentLayout>
  );
}
