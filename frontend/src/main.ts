import { createApp } from "vue";
import { createRouter, createWebHistory } from "vue-router";
import App from "./App.vue";
import "./style.css";
import { bootstrap, session } from "./composables/session";
import { installInteractionMotion } from "./lib/interaction_motion";
import { installSwipeBack } from "./lib/swipe-back";
const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: "/login", component: () => import("./views/LoginView.vue") },
    {
      path: "/",
      redirect: (to) => ({
        path:
          (
            {
              chat: "/chat",
              knowledge: "/knowledge",
              match: "/career/match",
              interview: "/career/interview",
              learning: "/career/learning",
              profile: "/account",
              credits: "/account",
              evaluation: "/evaluation",
            } as Record<string, string>
          )[String(to.query.page || "chat")] || "/chat",
      }),
    },
    { path: "/chat/:id?", component: () => import("./views/ChatView.vue") },
    {
      path: "/knowledge",
      component: () => import("./views/KnowledgeView.vue"),
      props: ({ query }) => ({
        wikiSlug: typeof query.wiki === "string" && /^[a-z0-9][a-z0-9_-]{0,127}$/i.test(query.wiki)
          ? query.wiki : undefined,
      }),
    },
    {
      path: "/career",
      component: () => import("./views/CareerLayout.vue"),
      children: [
        {
          path: "preparation",
          component: () => import("./views/PreparationView.vue"),
        },
        {
          path: ":section?",
          component: () => import("./views/CareerView.vue"),
        },
      ],
    },
    {
      path: "/interview/:id",
      component: () => import("./views/InterviewView.vue"),
    },
    { path: "/account", component: () => import("./views/AccountView.vue") },
    {
      path: "/executions/:id?",
      component: () => import("./views/ExecutionsView.vue"),
    },
    {
      path: "/evaluation",
      component: () => import("./views/EvaluationView.vue"),
      meta: { admin: true },
    },
    { path: "/:pathMatch(.*)*", redirect: "/chat" },
  ],
});
router.beforeEach(async (to) => {
  await bootstrap();
  if (!session.user && to.path !== "/login")
    return { path: "/login", query: { next: to.fullPath } };
  if (session.user && to.path === "/login") return "/chat";
  if (to.meta.admin && !session.user?.is_admin) return "/chat";
});
window.addEventListener("session-expired", () => {
  session.user = null;
  if (session.ready) void router.replace("/login");
});
const app = createApp(App).use(router);
app.onUnmount(installInteractionMotion());
app.onUnmount(installSwipeBack(router));
app.mount("#app");
