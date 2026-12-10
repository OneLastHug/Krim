import { Component, type ErrorInfo, type ReactNode } from "react";
import { Button } from "./ui/button";

export interface ErrorBoundaryProps {
  title?: string;
  resetKey?: string;
  children: ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
}

export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  override state: ErrorBoundaryState = { hasError: false };

  static getDerivedStateFromError(): ErrorBoundaryState {
    return { hasError: true };
  }

  override componentDidCatch(_error: Error, _info: ErrorInfo): void {
    // Do not log potentially sensitive payloads or stack details to console in production.
  }

  override componentDidUpdate(prevProps: ErrorBoundaryProps): void {
    if (this.state.hasError && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ hasError: false });
    }
  }

  private readonly retry = () => {
    this.setState({ hasError: false });
  };

  override render(): ReactNode {
    if (!this.state.hasError) {
      return this.props.children;
    }
    return (
      <section className="capability-page" role="alert">
        <span className="page-section-label">Krim Agent</span>
        <h2>{this.props.title ?? "页面渲染异常"}</h2>
        <p>当前区域遇到未预期的错误，可重试恢复或刷新页面。</p>
        <div style={{ display: "flex", gap: "8px", marginTop: "12px" }}>
          <Button variant="outline" onClick={this.retry}>重试</Button>
          <Button variant="ghost" onClick={() => window.location.reload()}>刷新页面</Button>
        </div>
      </section>
    );
  }
}
